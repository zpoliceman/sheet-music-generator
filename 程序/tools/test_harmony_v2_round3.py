"""Third-round guitar voicing, repeat routes and read-only print integration."""
from bisect import bisect_right
from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

from accompaniment_arrange import TUNING
from approved_guitar_grips import approved, chord_key, require_printed
from frozen_phrase_reading import frozen_plan
from guitar_capo import capo_at
from guitar_chord_diagrams import read_diagram
from guitar_complete_grip_motion import locked_note_ids
from guitar_pop_arrangement import locked
from guitar_print_guides import chart_library
from guitar_repeat_plan import block_label
from guitar_repeat_readability import build_plan
from guitar_song_form import source_digest
from guitar_variable_repeat import indexed_view, measure_timeline
from harmony_v2_planner import plan_song_harmony_v2
from listening_meter_projection import project_score
from listening_score_decisions import apply_decisions
from reviewed_guitar_picking import verified_reviews
from shared_original_picking import apply_first_pass
from regression_songs import SONGS
from test_harmony_v2_round1 import library_sources, load_source, project_with, window


PROGRAM = Path(__file__).resolve().parents[1]
BAR = 1920


def fixture(count=1):
    p = project_with([window(0, BAR * count)], count)
    v = p['accepted_vocal_project']
    v['timing'].update(knots=[dict(quarter=0, seconds=0.), dict(quarter=4*count, seconds=2.*count)],
                       score_start_quarter=0)
    v['statistics'] = dict(bar_ticks=BAR, total_ticks=BAR*count, measure_count=count)
    v.update(lyrics=dict(characters=[]), events=[])
    p['arrangements']['guitar']['configuration'] = dict(capo_fret=0)
    p['shared_analysis']['sections'] = [dict(kind='vocal', start_tick=0, end_tick=BAR*count)]
    return p


def note(name, string, fret, role='harmony', start=0, end=240, **extra):
    return dict(id=name, start_tick=start, end_tick=end, pitch_midi=TUNING[string]+fret,
                string=string, fret=fret, role=role, velocity=80, **extra)


def apply_chord(p, root, quality='', *, degree='I', function='T', alternatives=()):
    import harmony_v2_guitar
    plan = plan_song_harmony_v2(p)
    event, = plan['measures'][0]['events']
    event.update(root_pc=root, bass_pc=root, quality=quality, function=function, degree=degree)
    paths = [dict(score=score, events=[dict(play_measure=1, at=0, end_at=BAR,
                                           root_pc=r, quality=q, degree=d)])
             for score, r, q, d in [(0., root, quality, degree), *alternatives]]
    plan['phrase_candidates'][0]['paths'] = paths
    with patch.object(harmony_v2_guitar, 'plan_song_harmony_v2', return_value=plan):
        return harmony_v2_guitar.apply(p)


def six_strings(frets):
    strings = {int(s): f for s, f in frets.items()}
    return [(s, strings.get(s, -1)) for s in range(6, 0, -1)]


def check_notes(case, guitar):
    active_until = {}
    for n in sorted(guitar['notes'], key=lambda n: n['start_tick']):
        s, tick = n['string'], n['start_tick']
        case.assertGreater(n['end_tick'], tick, n['id'])
        case.assertLessEqual(active_until.get(s, tick), tick, n['id'])
        case.assertEqual(n['pitch_midi'], TUNING[s] + capo_at(guitar, tick) + n['fret'], n['id'])
        active_until[s] = n['end_tick']


def check_charts(case, p, protected=()):
    """Compare printed chart, visible six-string drawing and authoritative event at each span."""
    guide = chart_library(p)
    chords = p['arrangements']['guitar']['readable_harmony']
    rows = {row['id']: row for group in approved().values() for row in group.values()}
    events = []
    for measure in p['harmony_v2']['measures']:
        for e in measure['events']:
            tick = measure['start_tick'] + e['at']
            end = measure['start_tick'] + e['end_at']
            row = rows[e['grip_id']]
            case.assertEqual(e['shape_name'], row['和弦名'])
            case.assertEqual([f for _, f in six_strings(e['frets'])], row['frets_6_to_1'])
            case.assertEqual((e['root_pc'], e['quality'], e['bass_pc']),
                             ((row['root_pc'] + e['capo']) % 12, row['quality'],
                              (row['bass_pc'] + e['capo']) % 12))
            events.append((tick, end, e))
    # readable_harmony is also the source of chord text in the instrumental bars.
    audible = [h for h in chords if h['name'] != 'N.C.']
    case.assertEqual([(h['start_tick'], h['end_tick'], h['name']) for h in audible],
                     [(a, b, e['sounding_name']) for a, b, e in events])
    starts = [a for a, _, _ in events]
    for n in p['arrangements']['guitar']['notes']:
        if n['id'] in protected:
            continue
        tick = n['start_tick']
        i = bisect_right(starts, tick) - 1
        if i >= 0 and tick < events[i][1]:
            case.assertEqual(events[i][2]['frets'].get(str(n['string'])), n['fret'], n['id'])
    drawings = {k: read_diagram(ET.fromstring(v)) for k, v in guide['templates'].items()}
    case.assertTrue(guide['spans'])
    for span in guide['spans']:
        i = bisect_right(starts, span['start']) - 1
        case.assertGreaterEqual(i, 0)
        _, end, e = events[i]
        case.assertLessEqual(span['end'], end)
        ident = span['shape']
        chart = guide['grips'][ident]
        strings = six_strings(chart['frets'])
        require_printed(chart['name'], strings, span['start'])
        case.assertEqual((chart['name'], strings), (e['shape_name'], six_strings(e['frets'])))
        case.assertEqual(six_strings(drawings[ident]['frets']), strings)
    return len(guide['spans'])


class GripTests(unittest.TestCase):
    def test_missing_b_flat_respects_function(self):
        import harmony_v2_guitar as layer
        for function, degree, expected in [('T', 'I', 'maj7'), ('S', 'IV', 'maj7'), ('D', 'V/ii', '7')]:
            with self.subTest(function=function):
                event = dict(root_pc=10, quality='', bass_pc=10, degree=degree, function=function)
                row = layer.grip_candidates(event, 0)[0]
                self.assertEqual(chord_key(row['和弦名']), (10, expected, 10))

    def test_half_diminished_spelling_and_slash_bass(self):
        for spelling in ('Bm7-5', 'Bm7b5', 'Bm7♭5'):
            self.assertEqual(chord_key(spelling), (11, 'm7b5', 11))
            self.assertEqual(chord_key(spelling + '/F'), (11, 'm7b5', 5))

    def test_b_half_diminished_exact_grip_and_svg_at_two_capos(self):
        from shared_original_picking import original_measures
        for capo, root in ((0, 11), (3, 2)):
            with self.subTest(capo=capo):
                p = fixture()
                guitar = p['arrangements']['guitar']
                guitar['configuration']['capo_fret'] = capo
                result = apply_chord(p, root, 'm7b5', degree='viiø', function='D')
                event, = result['measures'][0]['events']
                self.assertEqual(event['grip_id'], 'user_b_half_diminished_x2323x')
                self.assertEqual((event['shape_name'], chord_key(event['sounding_name'])),
                                 ('Bm7♭5', (root, 'm7b5', root)))
                expected = [-1, 2, 3, 2, 3, -1]
                self.assertEqual([f for _, f in six_strings(event['frets'])], expected)
                form = original_measures(p, measure_timeline(p), [([], [], [])], [capo], {0})
                guide = chart_library(p)
                for grip in (p['arrangements']['guitar']['fingering_diagrams'][0], form[0]['grips'][0]['grip'],
                             guide['grips'][guide['spans'][0]['shape']]):
                    self.assertIsNone(grip['barre'])
                    self.assertEqual(grip['fingers'], {'5': 1, '4': 3, '3': 2, '2': 4})
                    self.assertEqual(grip['finger_count'], 4)
                drawing = ET.fromstring(next(iter(guide['templates'].values())))
                decoded = read_diagram(drawing)
                self.assertEqual([f for _, f in six_strings(decoded['frets'])], expected)
                self.assertEqual((decoded['position'], decoded['barre']), (1, None))
                lines = [float(e.get('stroke-width')) for e in drawing if e.get('class') == 'fret-line']
                self.assertGreater(lines[0], max(lines[1:]))
                xs = sorted(float(e.get('x1')) for e in drawing if e.get('class') == 'string-line')
                self.assertEqual([(float(e.get('x')), e.text) for e in drawing if e.get('class') == 'string-status'],
                                 [(xs[0], '×'), (xs[-1], '×')])

    def test_muted_first_string_rejected_on_default_and_library_grip(self):
        from guitar_pattern_selection import _shape
        sounding = dict(root_pc=11, bass_pc=11, quality='m7b5', name='Bm7♭5',
                        pitch_classes=[11, 2, 5, 9], key={'fifths': 0})
        strings = {'6': -1, '5': 2, '4': 3, '3': 2, '2': 3, '1': -1}
        for chord in (sounding, dict(sounding, default_frets=strings, default_shape='Bm7♭5')):
            for token in ('1', 'UH'):
                with self.subTest(token=token, published='default_shape' in chord), self.assertRaises(ValueError):
                    _shape(chord, 0, [token], {}, 0)
            shape, bass = _shape(chord, 0, ['B+2'], {}, 0)
            self.assertEqual(set(shape['frets']), {'2', '3', '4', '5'})
            self.assertEqual((shape['barre'], shape['finger_count'], bass), (None, 4, 5))

    def test_b_half_diminished_pdf_visible_marks_and_nut(self):
        import pypdfium2 as pdfium
        from platform_runtime import PRINT_PYTHON
        with patch.object(sys, 'path', [str(PROGRAM / 'HTML'), *sys.path]):
            from printing.vertical_profile import diagram
        grip = dict(name='Bm7♭5', frets={'5': 2, '4': 3, '3': 2, '2': 3}, barre=None)
        group = diagram(grip, 17.5, 0, 1, 0, '')
        html = ('<!doctype html><meta charset="utf-8"><style>@page{size:240px 240px;margin:0}'
                'body{margin:0;font-family:Microsoft YaHei,sans-serif}svg{display:block}</style>'
                '<svg viewBox="0 0 40 40" width="240" height="240">' + group + '</svg>')
        render = """from pathlib import Path
import sys
from platform_runtime import CHROME
from playwright.sync_api import sync_playwright
with sync_playwright() as driver:
    browser = driver.chromium.launch(executable_path=CHROME)
    page = browser.new_page()
    page.goto(Path(sys.argv[1]).as_uri())
    page.evaluate('document.fonts.ready')
    page.pdf(path=sys.argv[2], prefer_css_page_size=True, print_background=True)
    browser.close()
"""
        with TemporaryDirectory(prefix='stage-a-grip-') as temp:
            page = Path(temp)/'diagram.html'
            pdf = page.with_suffix('.pdf')
            page.write_text(html, encoding='utf8')
            subprocess.run([str(PRINT_PYTHON), '-B', '-X', 'utf8', '-c', render, str(page), str(pdf)],
                           cwd=PROGRAM/'tools', check=True)
            with pdfium.PdfDocument(pdf) as document:
                self.assertEqual(len(document), 1)
                sheet = document[0]
                text = sheet.get_textpage()
                self.assertIn('Bm7♭5', text.get_text_bounded())
                crosses = []
                for i in range(text.count_chars()):
                    if text.get_text_range(i, 1) == '×':
                        left, bottom, right, top = text.get_charbox(i)
                        crosses.append(((left + right)/2, bottom))
                self.assertEqual(len(crosses), 2)
                for (center, bottom), x in zip(sorted(crosses), (5, 30)):
                    self.assertAlmostEqual(center, x*4.5, delta=2)
                    self.assertGreater(bottom, sheet.get_height() - 15*4.5)
                pixels = sheet.render(scale=4/3).to_pil().convert('L')
                def ink(x, y):
                    return pixels.getpixel((round(x*6), round(y*6))) < 128
                # Read one column between strings to measure the printed horizontal strokes.
                def thickness(y):
                    return sum(ink(7.5, y + offset/6) for offset in range(-6, 7))
                self.assertGreater(thickness(15), thickness(19.75))
                for x, fret in ((10, 2), (15, 3), (20, 2), (25, 3)):
                    for row in range(1, 5):
                        self.assertEqual(ink(x + .8, 15 + (row-.5)*4.75), row == fret)
                for x in (12.5, 17.5, 22.5):
                    self.assertFalse(ink(x, 15 + 1.5*4.75))
                text.close()
                sheet.close()

    def test_absent_c_half_diminished_falls_back_to_approved_c_minor(self):
        p = fixture()
        self.assertNotIn((0, 'm7b5', 0), approved())
        result = apply_chord(p, 0, 'm7b5', degree='viiø', function='D')
        event, = result['measures'][0]['events']
        self.assertEqual(chord_key(event['shape_name']), (0, 'm', 0))
        check_charts(self, p)

    def test_strict_phrase_feedback_preserves_all_six_attacks_within_score_limit(self):
        for delta, expected_root in [(1.5, 4), (1.51, 3)]:
            with self.subTest(delta=delta):
                p = fixture()
                # All approved Eb minor shapes mute string six. E minor can take six attacks.
                notes = [note(str(s), s, f, 'bass' if s == 6 else 'harmony')
                         for s, f in zip(range(6, 0, -1), (0, 2, 2, 0, 0, 0))]
                p['arrangements']['guitar']['notes'] = deepcopy(notes)
                result = apply_chord(p, 3, 'm', alternatives=[(-delta, 4, 'm', 'iii')])
                self.assertEqual(result['measures'][0]['events'][0]['root_pc'], expected_root)
                remapped = p['arrangements']['guitar']['notes']
                if delta <= 1.5:
                    self.assertCountEqual([n['id'] for n in remapped], [n['id'] for n in notes])
                self.assertTrue(result['playability_adjustments'])
                check_notes(self, p['arrangements']['guitar'])

    def test_redundant_attack_fallback_preserves_locked_notes_bass_and_core_tones(self):
        p = fixture()
        guitar = p['arrangements']['guitar']
        lead = note('solo', 6, 7, role='instrumental_melody', end=600)
        chosen = note('chosen', 5, 4, selection_action_id='pick-1', end=600)
        attacks = [note('bass', 4, 0, 'bass'), note('A', 3, 2), note('D', 2, 3),
                   note('F#', 1, 2), note('duplicate', 5, 5)]
        guitar['notes'] = [deepcopy(lead), deepcopy(chosen), *attacks]
        guitar['attack_events'] = [dict(start_tick=0, kind='strum',
                                       note_ids=[n['id'] for n in attacks])]
        result = apply_chord(p, 2)
        remapped = p['arrangements']['guitar']
        by_id = {n['id']: n for n in remapped['notes']}
        self.assertEqual(by_id['solo'], lead)
        self.assertEqual(by_id['chosen'], chosen)
        self.assertIn('bass', by_id)
        self.assertEqual(set(n['pitch_midi'] % 12 for n in by_id.values()
                             if n['id'] not in ('solo', 'chosen')), {2, 6, 9})
        dropped = {n['id'] for n in attacks} - set(by_id)
        self.assertEqual(len(dropped), 1)
        self.assertEqual(set(remapped['attack_events'][0]['note_ids']), {n['id'] for n in attacks} - dropped)
        self.assertTrue(dropped <= {a.get('note_id') for a in result['playability_adjustments']})
        check_notes(self, remapped)

    def test_alternate_slash_grip_precedes_dropping_the_fifth_attack(self):
        p = fixture()
        g = p['arrangements']['guitar']
        g['notes'] = [note(str(s), s, f, 'bass' if s == 6 else 'harmony')
                      for s, f in ((6, 2), (4, 0), (3, 2), (2, 3), (1, 2))]
        plan = apply_chord(p, 2)
        event, = plan['measures'][0]['events']
        self.assertEqual(chord_key(event['shape_name']), (2, '', 6))
        self.assertEqual(len(p['arrangements']['guitar']['notes']), 5)
        check_notes(self, p['arrangements']['guitar'])

    def test_cross_bar_unlocked_sustain_releases_for_four_new_attacks(self):
        import harmony_v2_guitar as layer
        p = fixture(2)
        guitar = p['arrangements']['guitar']
        locks = [note('solo', 5, 0, role='instrumental_melody', end=2*BAR),
                 note('selected', 6, 0, selection_action_id='pick', end=2*BAR)]
        guitar['notes'] = [*deepcopy(locks), note('carry', 4, 0, start=BAR-240, end=BAR+120)]
        for s, fret in ((4, 0), (3, 2), (2, 3), (1, 2)):
            guitar['notes'].append(note(str(s), s, fret, 'bass' if s == 4 else 'harmony',
                                       start=BAR, end=BAR+480))
        plan = plan_song_harmony_v2(p, top_k=0)
        for m in plan['measures']:
            e, = m['events']
            e.update(root_pc=2, quality='', bass_pc=2, degree='V', function='D')
        with patch.object(layer, 'plan_song_harmony_v2', return_value=plan):
            result = layer.apply(p)
        notes = p['arrangements']['guitar']['notes']
        self.assertEqual(len(notes), 7)
        self.assertEqual([n for n in notes if n['id'] in ('solo', 'selected')], locks)
        self.assertEqual(next(n['end_tick'] for n in notes if n['id'] == 'carry'), BAR)
        self.assertTrue(any(a.get('note_id') == 'carry' and a.get('end_tick') == BAR
                            for a in result['playability_adjustments']))
        check_notes(self, p['arrangements']['guitar'])

    def test_cross_bar_search_keeps_sustain_when_another_string_is_free(self):
        import harmony_v2_guitar as layer
        p = fixture(2)
        g = p['arrangements']['guitar']
        g['notes'] = [note('carry', 5, 2, start=BAR-240, end=BAR+120)]
        for s, fret in ((5, 6), (4, 8), (3, 8), (2, 7), (1, 6)):
            g['notes'].append(note(str(s), s, fret, 'bass' if s == 5 else 'harmony',
                                   start=BAR, end=BAR+480))
        plan = plan_song_harmony_v2(p, top_k=0)
        for root, m in zip((4, 3), plan['measures']):
            e, = m['events']
            e.update(root_pc=root, quality='m', bass_pc=root, degree='iii', function='T')
        with patch.object(layer, 'plan_song_harmony_v2', return_value=plan):
            result = layer.apply(p)
        notes = p['arrangements']['guitar']['notes']
        carry = next(n for n in notes if n['id'] == 'carry')
        self.assertEqual((carry['string'], carry['end_tick']), (6, BAR+120))
        self.assertEqual(len(notes), 6)
        self.assertFalse(any(a['kind'] in ('trim_sustain', 'drop_redundant_harmony')
                             for a in result['playability_adjustments']))

    def test_verification_failure_leaves_project_and_original_notes_untouched(self):
        import harmony_v2_guitar as layer
        p = fixture()
        guitar = p['arrangements']['guitar']
        guitar['notes'] = [note('adapt', 3, 7, start=0, end=60),
                          note('fixed1', 6, 2, role='solo', start=240, end=600),
                          note('fixed2', 6, 3, role='solo', start=360, end=480)]
        baseline = deepcopy(p)
        with self.assertRaises((ValueError, RuntimeError, AssertionError)):
            layer.apply(p)
        self.assertEqual(p, baseline)

    def test_recurring_chord_keeps_same_voicing_despite_new_fret_preference(self):
        import harmony_v2_guitar as layer
        p = fixture(2)
        rows = list(approved()[11, 'm7', 11].values())
        g = p['arrangements']['guitar']
        for bar, row in enumerate(rows):
            for s, f in zip(range(6, 0, -1), row['frets_6_to_1']):
                if f >= 0:
                    g['notes'].append(note(f'{bar}-{s}', s, f, start=bar*BAR, end=bar*BAR+240))
        plan = plan_song_harmony_v2(p, top_k=0)
        for m in plan['measures']:
            e, = m['events']
            e.update(root_pc=11, quality='m7', bass_pc=11, degree='iii', function='T')
        with patch.object(layer, 'plan_song_harmony_v2', return_value=plan):
            realized = layer.apply(p)
        self.assertEqual([m['events'][0]['grip_id'] for m in realized['measures']], [rows[0]['id']]*2)

    def test_capo_change_splits_span_and_suggestions_are_read_only(self):
        p = fixture()
        g = p['arrangements']['guitar']
        g['configuration']['capo_segments'] = [dict(start_tick=0, capo_fret=0),
                                              dict(start_tick=960, capo_fret=2)]
        before = deepcopy(g['configuration'])
        plan = apply_chord(p, 2)
        self.assertEqual([(e['at'], e['end_at'], e['capo']) for e in plan['measures'][0]['events']],
                         [(0, 960, 0), (960, BAR, 2)])
        self.assertEqual(p['arrangements']['guitar']['configuration'], before)
        self.assertEqual({s['scope'] for s in plan['capo_suggestions']}, {'song', 'key_segment'})
        for s in plan['capo_suggestions']:
            self.assertEqual([v['capo'] for v in s['candidates']], list(range(8)))
            recommended = s['recommended_capo']
            if isinstance(recommended, list):
                self.assertTrue(s['keep_current'])
                self.assertEqual(recommended, s['current_capo'])
            else:
                self.assertIn(recommended, range(8))
            self.assertTrue(s['reason'])

    def test_idempotent_cache_and_legacy_guards(self):
        from approved_guitar_arrangement import apply as approve
        from guitar_pop_arrangement import arrange
        import harmony_v2_guitar as layer
        p = fixture()
        g = p['arrangements']['guitar']
        g['approved_guide_changes'] = {'1000000': {'shape_name': 'stale'}}
        result = layer.apply(p)
        self.assertEqual(result['version'], 'harmony_v2_round3')
        self.assertEqual(result['source_digest'], source_digest(p))
        self.assertNotIn('1000000', p['arrangements']['guitar']['approved_guide_changes'])
        baseline = deepcopy(p)
        with patch.object(layer, 'plan_song_harmony_v2', side_effect=AssertionError('cache miss')):
            self.assertIs(layer.apply(p), result)
            self.assertFalse(arrange(p))
            self.assertFalse(arrange(p, performance_only=True))
            self.assertFalse(approve(p))
        self.assertEqual(p, baseline)
        p['right_hand_selection'] = {'edition': 'user'}
        selected = deepcopy(p)
        with patch.object(layer, 'plan_song_harmony_v2', side_effect=AssertionError('replanned selection')):
            layer.apply(p)
        self.assertEqual(p, selected)

    def test_reloaded_grip_library_matches_the_new_input_digest(self):
        import approved_guitar_grips as library
        import harmony_v2_guitar as layer

        project = fixture()
        before = layer.apply(project)
        ident = before['measures'][0]['events'][0]['grip_id']
        catalogue = json.loads(library.CONFIG.read_bytes())
        row = next(r for r in catalogue['指型'] if r['id'] == ident)
        row['id'] = 'revised-' + ident
        self.addCleanup(approved.cache_clear)
        with TemporaryDirectory() as directory:
            source = Path(directory) / 'revision.json'
            source.write_text(json.dumps(catalogue), encoding='utf8')
            with patch.object(library, 'CONFIG', source), patch.object(layer, 'CONFIG', source):
                after = layer.apply(project)
                self.assertNotEqual(after['input_digest'], before['input_digest'])
                self.assertEqual(after['measures'][0]['events'][0]['grip_id'], row['id'])
                self.assertIs(layer.apply(project), after)

    def test_stale_input_or_remapped_content_invalidates_cache(self):
        import harmony_v2_guitar as layer
        p = fixture()
        old = layer.apply(p)
        # A stale guide override changes the source even when all acoustic inputs match.
        p['arrangements']['guitar']['approved_guide_changes']['1000000'] = {'shape_name': 'stale'}
        replacement = layer.apply(p)
        self.assertIsNot(replacement, old)
        self.assertEqual(replacement['input_digest'], old['input_digest'])
        self.assertEqual(p['arrangements']['guitar']['approved_guide_changes'], {})
        p['arrangements']['guitar']['configuration']['capo_fret'] = 2
        new = layer.apply(p)
        self.assertNotEqual(new['input_digest'], replacement['input_digest'])
        self.assertTrue(all(e['capo'] == 2 for m in new['measures'] for e in m['events']))

    def test_legacy_verifier_repairs_only_unapproved_active_grip_from_the_table(self):
        import harmony_v2_guitar as layer
        from approved_guitar_arrangement import apply as approve
        for bound in (False, True):
            with self.subTest(bound_performance=bound):
                project = fixture()
                harmony = layer.apply(project)
                original = deepcopy(harmony)
                expected, = harmony['measures'][0]['events']
                guitar = project['arrangements']['guitar']
                if bound:
                    grip = dict(name=expected['shape_name'], frets={'6': 20})
                    project['guitar_performance_edition'] = dict(source=source_digest(project),
                        measures=[dict(grips=[dict(at=0, grip=grip)])])
                else:
                    guitar['fingering_diagrams'][0]['frets'] = {'6': 20}
                with patch('approved_guitar_arrangement.arrange', side_effect=AssertionError('legacy rewrite')):
                    self.assertTrue(approve(project))
                    self.assertFalse(approve(project))
                if not bound:
                    guide = chart_library(project)
                    grip = guide['grips'][guide['spans'][0]['shape']]
                self.assertEqual((grip['name'], six_strings(grip['frets'])),
                                 (expected['shape_name'], six_strings(expected['frets'])))
                self.assertEqual(project['harmony_v2'], original)


class RepeatTests(unittest.TestCase):
    def test_editor_does_not_extend_last_printed_grip_across_silent_bar(self):
        from harmony_v2_guitar import apply
        from printed_guitar_baseline import editor_project, extract, file_hash

        p = fixture(3)
        p['shared_analysis']['harmony_windows'] = [window(BAR, 2*BAR)]
        plan = apply(p)
        middle, = plan['measures'][1]['events']
        measures = [dict(printed_measure=i+1, changes=[], notes=[]) for i in range(3)]
        measures[1]['changes'] = [dict(at=0, name=middle['shape_name'], frets=middle['frets'])]
        with TemporaryDirectory(prefix='round3-editor-rest-') as tmp:
            directory = Path(tmp)
            prepared = directory/'prepared'
            (prepared/'guitar').mkdir(parents=True)
            (prepared/'project.json').write_text(json.dumps(p), encoding='utf8')
            (prepared/'guitar/repeat_plan.json').write_text(json.dumps(
                dict(blocks=[1], actual_measure_timeline=measure_timeline(p))), encoding='utf8')
            pdf = directory/'synthetic.pdf'
            pdf.write_bytes(b'synthetic layout binding')
            (directory/'身份.json').write_text(json.dumps(dict(song='test', pdf=file_hash(pdf), pages=1)), encoding='utf8')
            with patch('printed_guitar_baseline.read_stationary_score', return_value=measures):
                baseline = extract(directory, pdf)
            self.assertEqual([bool(m['grips']) for m in baseline['measures']], [False, True, False])
            with patch('guitar_pattern_selection.describe_source', return_value={'eligible_measures': []}):
                result = editor_project(directory, baseline)
            rows = result['arrangements']['guitar']['readable_harmony']
            self.assertEqual([h['name'] for h in rows], ['N.C.', middle['sounding_name'], 'N.C.'])

    def test_restored_pickup_and_meter_drive_print_route_without_rewriting_vocal_grid(self):
        from harmony_v2_guitar import apply

        p = fixture(3)
        voice = p['accepted_vocal_project']
        voice['timing']['measure_timeline'] = voice['timing']['measure_timeline'][:1]
        p['bar_boundary_revision'] = {'measure_timeline': deepcopy(voice['timing']['measure_timeline'])}
        locked_voice, revision = deepcopy(voice), deepcopy(p['bar_boundary_revision'])
        expected = [dict(number=i, start_tick=a, end_tick=b, start_seconds=a/960.,
                         end_seconds=b/960., meter=meter, pickup=(i==1))
                    for i, (a, b, meter) in enumerate([(0,480,[4,4]), (480,1920,[6,8]),
                                                      (1920,3840,[4,4])], 1)]
        saved = {'actual_measure_timeline': deepcopy(expected)}
        harmony = apply(p, repeat_plan=saved)
        self.assertEqual(measure_timeline(p), expected)
        shared, vocal, bars = indexed_view(p)
        self.assertEqual(bars, expected)
        old = build_plan(shared, vocal, p['arrangements']['guitar'], lambda *args: 'source',
                         lambda *_: 'digest', block_label, lambda *_: [], actual_timeline=bars)
        self.assertEqual(frozen_plan(p, old)['actual_measure_timeline'], expected)
        self.assertIs(apply(p, repeat_plan=saved), harmony)
        self.assertEqual(voice, locked_voice)
        self.assertEqual(p['accepted_vocal_project'], locked_voice)
        self.assertEqual(p['bar_boundary_revision'], revision)
        measure_timeline(p)[0]['meter'][0] = 9
        self.assertEqual(measure_timeline(p), expected)

    def test_first_pass_splits_on_differing_chords_and_preserves_both_matching_runs(self):
        length = 17
        p = fixture(2 * length)
        bars = measure_timeline(p)
        def measure(i):
            root, quality = (8, 'm') if i == length+8 else (5, 'm7')
            return dict(grips=[dict(at=0, grip=dict(root=root, quality=quality, bass=root))],
                        notes=[dict(at=0, length=120, string=1 if i < length else 2)])
        measures = [measure(i) for i in range(2*length)]
        original = deepcopy(measures)
        groups, _, _ = apply_first_pass(measures, bars, [dict(starts=[0, length], length=length)])
        self.assertEqual([(g['starts'], g['length']) for g in groups],
                         [([0, 17], 8), ([9, 26], 8)])
        for i in range(length):
            self.assertEqual(measures[i+length], original[i+length if i == 8 else i])

    def test_frozen_saved_and_new_candidates_must_agree_on_each_nonvariant_bar(self):
        p = fixture(16)
        bars = measure_timeline(p)
        guitar = p['arrangements']['guitar']
        guitar['readable_harmony'] = [dict(start_tick=b['start_tick'], end_tick=b['end_tick'],
                                           name='Fm7', root_pc=5, quality='m7', bass_pc=5)
                                      for b in bars]
        p['harmony_v2'] = {'version': 'harmony_v2_round3'}
        assessment = dict(valid=True, version=2, continuous_return_seconds=16., variant_regions=0,
                          shared_note_duration_ratio=1., reading_gain=3.)
        candidate = dict(first=1, second=9, length=8, last=16, method='repeat', second_ending_last=None,
                         phrase_reuse_assessment=assessment, reading_gain=3.)
        shared, vocal, bars = indexed_view(p)
        old = build_plan(shared, vocal, guitar, lambda *args: 'Fm7',
                         lambda *_: 'source', block_label, lambda *_: [candidate], actual_timeline=bars)
        linear = build_plan(shared, vocal, guitar, lambda *args: 'Fm7',
                            lambda *_: 'source', block_label, lambda *_: [], actual_timeline=bars)
        self.assertEqual(len(old['repeat_groups']), 1)
        with patch('sung_phrase_returns.whole_phrase_candidates', return_value=[]), \
                patch('similar_accompaniment.similar_candidates', return_value=[]):
            matching = frozen_plan(p, deepcopy(old))
            self.assertEqual(matching['repeat_groups'], old['repeat_groups'])

        guitar['readable_harmony'][15].update(name='Abm', root_pc=8, quality='m', bass_pc=8)
        # Force the upstream melody/similarity scorers to still nominate the stale group.
        # Neither scorer can make the differing sixteenth bar safe to fold.
        with patch('sung_phrase_returns.whole_phrase_candidates', return_value=[candidate]), \
                patch('similar_accompaniment.similar_candidates', return_value=[candidate]):
            for saved in [old, linear]:
                honest = frozen_plan(p, deepcopy(saved))
                self.assertFalse(honest['repeat_groups'])
                self.assertFalse(any(o['first'] <= 16 <= o['last'] for b in honest['blocks']
                                     for o in b['occurrences'][1:]))


@unittest.skipUnless(SONGS, "未配置本机回归曲库")
class LibraryTests(unittest.TestCase):
    def test_all_23_sources_and_four_layout_meters(self):
        import harmony_v2_guitar as layer
        sources = library_sources()
        self.assertEqual(len(sources), 23)
        self.assertEqual(sum(map(len, approved().values())), 132)
        self.assertEqual(len(approved()), 114)
        representatives = {}
        counts = Counter()
        adjustment_kinds = Counter()
        song_capos = Counter()
        started = perf_counter()
        apply_seconds = 0.
        for title, path in sources.items():
            with self.subTest(source=title):
                disk_digest = hashlib.sha256(path.read_bytes()).digest()
                project, repeat = load_source(path)
                # An independent baseline includes the existing print-time listening decisions.
                baseline = deepcopy(project)
                project_score(baseline)
                apply_decisions(baseline)
                old = baseline['arrangements']['guitar']
                reviews = verified_reviews(baseline)
                locks = locked_note_ids(old)
                start = perf_counter()
                plan = layer.apply(project, repeat_plan=repeat)
                apply_seconds += perf_counter() - start
                superseded = {r['key']: r for r in plan.get('superseded_picking_reviews', ())}
                for key, item in superseded.items():
                    old_root = chord_key(item['old_chord'])[0]
                    overlapping = [
                        e for m in plan['measures'] for e in m['events']
                        if m['start_tick'] + e['at'] < item['end_tick']
                        and m['start_tick'] + e['end_at'] > item['start_tick']
                    ]
                    self.assertTrue(overlapping)
                    self.assertTrue(all(e['root_pc'] != old_root for e in overlapping))
                active_reviews = [r for r in reviews if r['key'] not in superseded]
                protected = {n['id']: n for n in old['notes'] if locked(n, locks)
                             or n.get('selection_action_id') or any(
                                 r['start_tick'] < n['end_tick'] and n['start_tick'] < r['end_tick']
                                 for r in active_reviews)}
                self.assertEqual(project['accepted_vocal_project'], baseline['accepted_vocal_project'])
                self.assertEqual(project.get('bar_boundary_revision'), baseline.get('bar_boundary_revision'))
                self.assertEqual(measure_timeline(project), measure_timeline(baseline))
                self.assertEqual(project['shared_analysis']['harmony_windows'],
                                 baseline['shared_analysis']['harmony_windows'])
                g = project['arrangements']['guitar']
                for field in ['capo', 'capo_segments', 'capo_fret']:
                    self.assertEqual(g.get(field), old.get(field))
                    self.assertEqual(g['configuration'].get(field), old['configuration'].get(field))
                self.assertEqual({n['id']: n for n in g['notes'] if n['id'] in protected}, protected)
                self.assertEqual(verified_reviews(project), active_reviews)
                check_notes(self, g)
                counts['printed_spans'] += check_charts(self, project, protected)
                counts['locked_notes'] += len(protected)
                counts['notes'] += len(g['notes'])
                counts['songs'] += 1
                counts['reviews'] += len(active_reviews)
                counts['adjustments'] += len(plan['playability_adjustments'])
                adjustment_kinds.update(a['kind'] for a in plan['playability_adjustments'])
                song, = [s for s in plan['capo_suggestions'] if s['scope'] == 'song']
                capo = song['recommended_capo']
                song_capos[(song['keep_current'], tuple(capo) if isinstance(capo,list) else capo)] += 1
                counts['capo_keep'] += int(song['keep_current'])
                counts['key_segments'] += sum(s['scope'] == 'key_segment' for s in plan['capo_suggestions'])
                meters = Counter(b['meter'] for b in plan['measures'])
                for meter in ('4/4', '3/4', '6/8', '4/8'):
                    if meters[meter]:
                        # Prefer single-meter projects, then the shortest representative.
                        rank = (len(meters), len(plan['measures']))
                        if meter not in representatives or rank < representatives[meter][0]:
                            representatives[meter] = (rank, path, disk_digest)
                self.assertEqual(hashlib.sha256(path.read_bytes()).digest(), disk_digest)

        audit_seconds = perf_counter() - started
        print(f'\nRound 3 standalone {dict(counts)}, apply {apply_seconds:.3f}s, '
              f'audit {audit_seconds:.3f}s, adjustments {dict(adjustment_kinds)}, '
              f'whole-song (keep, recommended capo) {dict(song_capos)}', flush=True)
        self.assertTrue(0 < counts['printed_spans'])
        self.assertEqual(set(representatives), {'4/4', '3/4', '6/8', '4/8'})
        self.assertEqual(len({v[1] for v in representatives.values()}), 4)
        script = PROGRAM / 'HTML/scripts/prepare_print_source.py'
        runtime = PROGRAM / 'HTML/runtime'
        from harmonic_drum_adaptive import print_cache_dirs, refresh_shared
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        for meter, (_, source, original) in representatives.items():
            with self.subTest(layout=meter):
                expected = json.loads(source.read_bytes())
                vocal = expected['accepted_vocal_project']
                native = vocal['timing'].get('measure_timeline', [])
                expected['shared_analysis'] = refresh_shared(expected['shared_analysis'], vocal,
                                                              print_cache_dirs(source.parent))
                project_score(expected)
                apply_decisions(expected)
                route = json.loads((source.parent/'guitar/repeat_plan.json').read_bytes())
                prepare_default_instrumentals(expected, source_dir=source.parent,voice_policy_version='3.2',
                                              repeat_plan={**route, 'instrumental_source_timeline':native})
                with TemporaryDirectory(prefix='harmony-v2-round3-', dir=runtime) as temp:
                    output = Path(temp) / 'score'
                    t = perf_counter()
                    proc = subprocess.run([sys.executable, '-B', '-X', 'utf8', str(script), '--layout-only',
                                           '--source', str(source.parent), '--output', str(output)],
                                          capture_output=True, encoding='utf-8', errors='replace')
                    self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
                    prepared = json.loads((output / 'project.json').read_bytes())
                    self.assertEqual(prepared['harmony_v2']['digest'], expected['harmony_v2']['digest'])
                    self.assertTrue((output/'guitar/repeat_plan.json').is_file())
                    self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), original)
                    print(f'Round 3 layout {meter}: {source.parents[2].name} {perf_counter()-t:.3f}s',
                          flush=True)


if __name__ == '__main__':
    unittest.main()
