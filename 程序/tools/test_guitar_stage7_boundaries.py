"""演唱固定型、扫弦可见指型和唱段入口的隔离回归。"""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from continuous_accompaniment_seed import (_fresh_entry_release, bind_vocal_entry_prototype,
                                            release_ordinary_boundary_tails, validate_vocal_entry_handover)
from export_timing_revision import NS, render_row, write_variable_repeat_score
from guitar_phrase_voicing import _arrange_phrase_guitar
from guitar_print_guides import chart_library
import guitar_section_patterns as patterns
from guitar_strum_notation import read_visible_strums
from guitar_voice_reduction import require_voice_plan
from phrase_harmony_arrange import generate_slots, ordinary, repair_guitar
from test_guitar_tab_marks import score_fixture, pluck
from test_instrumental_rhythm_v2 import score, note


def pattern_project(count=2):
    notes = [note(i * 1920, section='vocal', role='bass', string=5, length=480) for i in range(count)]
    project = score(notes, count=count, kind='vocal')
    g = project['arrangements']['guitar']
    chords = g['readable_harmony']
    end = 1920 * count
    c = chords.pop()
    chords.extend([dict(c, end_tick=end-960), dict(c, id='turn', start_tick=end-960, end_tick=end-480),
                   dict(id='gap', start_tick=end-480, end_tick=end+240, name='N.C.',
                        root_pc=None, bass_pc=None, pitch_classes=[])])
    for h in chords:
        h.update(key=dict(tonic_pc=0, fifths=0, label='C', tonic='C'))
    project['shared_analysis'].update(harmony=deepcopy(chords),
        sections=[dict(kind='vocal', start_tick=0, end_tick=end-752),
                  dict(kind='outro', start_tick=end-752, end_tick=end+240)])
    g['configuration']['common_grip_preference_version'] = 2
    return project


class PatternTests(unittest.TestCase):
    def test_simple_fixed_pattern_also_stops_before_no_chord(self):
        p = pattern_project()
        g = p['arrangements']['guitar']
        g['configuration'].pop('common_grip_preference_version')
        revised, audit = patterns.arrange_section_patterns(p)
        self.assertEqual(audit['arranged_measures'], [1])
        self.assertEqual(audit['exceptions'][0]['reason'], 'preserve_no_chord_boundary')
        self.assertTrue(patterns.assess_section_patterns(revised, p)['valid'])

    def test_no_chord_at_last_beat_keeps_existing_notes_and_blocks_fake_exception(self):
        project = pattern_project()
        original = deepcopy(project)
        revised, audit = patterns.arrange_section_patterns(project)
        self.assertEqual(project, original)
        self.assertEqual(audit['arranged_measures'], [1])
        self.assertEqual(audit['exceptions'][0]['reason'], 'preserve_no_chord_boundary')
        g = revised['arrangements']['guitar']
        self.assertEqual([n for n in g['notes'] if n['start_tick'] >= 1920],
                         original['arrangements']['guitar']['notes'][1:])
        self.assertTrue(patterns.assess_section_patterns(revised, project)['valid'])
        g['section_patterns']['exceptions'][0]['reason'] = 'preserve_source_silence'
        self.assertIn('editable_scope_changed_without_source_evidence',
                      patterns.assess_section_patterns(revised, project)['errors'])

    def test_short_internal_gap_overlap_and_unconfirmed_chord_are_not_editable(self):
        for end, begin, flags in ((305, 320, {}), (480, 479, {}), (480, 480, {'confirmed': False}),
                                  (480, 480, {'root_pc': None}), (480, 480, {'name': 'N.C.'})):
            with self.subTest(end=end, begin=begin, flags=flags):
                p = pattern_project(1)
                g = p['arrangements']['guitar']
                c = g['readable_harmony'][0]
                g['readable_harmony'] = [dict(c, end_tick=end), dict(c, start_tick=begin, end_tick=1920, **flags)]
                selected, exceptions = patterns._editable_bars(p, patterns.section_blocks(p))
                self.assertFalse(selected)
                self.assertEqual(exceptions[0]['reason'], 'preserve_no_chord_boundary')

    def test_only_boundary_measure_is_preserved(self):
        p = pattern_project(1)
        revised, audit = patterns.arrange_section_patterns(p)
        self.assertEqual(audit['arranged_measures'], [])
        self.assertEqual(p['arrangements']['guitar']['notes'], revised['arrangements']['guitar']['notes'])
        self.assertTrue(patterns.assess_section_patterns(revised, p)['valid'])

    def test_boundary_is_excluded_from_full_grip_scoring_and_harmony_coverage(self):
        from guitar_harmony_coverage import assess
        p = pattern_project()
        p['shared_analysis']['input_binding'] = {}
        p['arrangements']['guitar']['configuration'].update(complete_grip_motion_version=1, song_grips_version=1)
        revised, _ = patterns.arrange_section_patterns(p)
        coverage = assess(revised)
        self.assertTrue(coverage['passed'])
        self.assertEqual(coverage['checked_windows'], 1)
        self.assertIn('gap', [w['chord_id'] for w in coverage['outside_scope']])
        self.assertTrue(patterns.assess_section_patterns(revised, p)['valid'])

    def test_chord_endpoints_and_supported_subdivision(self):
        p = pattern_project(1)
        g = p['arrangements']['guitar']
        c, _, gap = g['readable_harmony']
        g['readable_harmony'] = [dict(c, end_tick=240), dict(c, id='next', start_tick=240, end_tick=1920),
                                 dict(gap, start_tick=1920)]
        revised, audit = patterns.arrange_section_patterns(p, {'accompaniment': SimpleNamespace(source={}, attacks=[])})
        self.assertEqual(audit['sections'][0]['step_ticks'], 240)
        self.assertTrue(patterns.assess_section_patterns(revised, p)['valid'])
        g['readable_harmony'][0]['end_tick'] = g['readable_harmony'][1]['start_tick'] = 120
        selected, exceptions = patterns._editable_bars(p, patterns.section_blocks(p))
        self.assertFalse(selected)
        self.assertEqual(exceptions[0]['reason'], 'preserve_off_grid_chord_boundary')


def strum_project(close=False, attack=False):
    p, bars = score_fixture()
    g = p['arrangements']['guitar']
    start = 600 if attack else 480
    end = start + 120 if close else 960
    shapes = [('D', 480 if attack else 384, start, [2, 3, 2, 0, -1, -1]),
              ('Em', start, end, [0, 0, 0, 2, 2, 0]),
              ('C', end, end + 297, [0, 1, 0, 2, 3, -1])]
    g['fingering_diagrams'] = [
        dict(id='chart'+label, chord_id=label, start_tick=a, end_tick=b, shape_name=label,
             sounding_name=label, simplified=False, frets={str(i): f for i, f in enumerate(frets, 1)})
        for label, a, b, frets in shapes]
    g['notes'] = [pluck('early', 480 if attack else 240, 3, 2, 120 if attack else 240)]
    g['selected_pattern_actions'] = []
    g['default_pattern_actions'] = []
    g['readable_harmony'] = [dict(g['readable_harmony'][0], end_tick=3840)]
    p['shared_analysis']['sections'][0]['kind'] = 'vocal'
    for t in ([start, end, end + 120] if close else [start, 720, 840, end, end + 120]):
        strings = [5, 4, 3, 2, 1]
        frets = shapes[1 if t < end else 2][3]
        group = [pluck(f'play{t}_{s}', t, s, frets[s-1]) for s in strings]
        g['notes'].extend(group)
        g['default_pattern_actions'].append(dict(id=f'strum{t}', kind='strum', direction='down', start_tick=t,
            strings=strings, note_ids=[n['id'] for n in group], action_span_ticks=120))
    return p, g, bars


class VisibleStrumTests(unittest.TestCase):
    def test_short_empty_or_plucked_grip_never_displaces_a_sweep(self):
        for attack in (False, True):
            project, g, bars = strum_project(attack=attack)
            original = deepcopy(project)
            for guide in (None, chart_library(project)):
                with self.subTest(attack=attack, guide=bool(guide)):
                    root = ET.fromstring(render_row(project, bars[:1], True, guide_charts=guide))
                    decoded, errors = read_visible_strums(root, g)
                    self.assertEqual(errors, [])
                    self.assertCountEqual([n[0] for n in decoded],
                                          [i for e in g['default_pattern_actions'] for i in e['note_ids']])
                    charts = [n for n in root.iter(NS+'g') if n.get('class') == 'chord-diagram']
                    self.assertEqual([c.get('data-start-tick') for c in charts], ['600' if attack else '480', '960'])
                    charts[0].set('visibility', 'hidden')
                    self.assertEqual(len(read_visible_strums(root, g)[1]), 3)
            self.assertEqual(original, project)

    def test_two_very_close_sweeps_expand_together_and_resist_geometry_tampering(self):
        p, g, bars = strum_project(close=True)
        for guide in (None, chart_library(p)):
            with self.subTest(guide=bool(guide)):
                root = ET.fromstring(render_row(p, bars[:1], True, guide_charts=guide))
                self.assertEqual(read_visible_strums(root, g)[1], [])
                charts = [n for n in root.iter(NS+'g') if n.get('class') == 'chord-diagram']
                def center(d):
                    if guide:
                        return float(d.get('transform').split('(')[1].split(',')[0])
                    return float(d.find(NS+'text').get('x'))
                self.assertGreaterEqual(center(charts[1]) - center(charts[0]), 72)
                next(c for c in charts[0] if c.get('class') == 'pressed-string').set('cx', '0.125')
                self.assertTrue(read_visible_strums(root, g)[1])

    def test_manual_sweeps_and_repeat_score_are_read_back_from_real_svg(self):
        p, g, _ = strum_project()
        g['selected_pattern_actions'] = g.pop('default_pattern_actions')
        with TemporaryDirectory() as tmp:
            dest = Path(tmp)
            (dest/'rows').mkdir()
            (dest/'score.html').write_text('<nav></nav><section class="score-row"></section>', 'utf8')
            check = write_variable_repeat_score(p, dest)
            self.assertTrue(check['valid'] and check['complete_vocal_layers_and_unique_tab'])
            rows = [ET.parse(f).getroot() for f in (dest/'rows').glob('repeat*.svg')]
            self.assertEqual(sum(len(read_visible_strums(row, g)[0]) for row in rows), 25)

    def test_later_sweep_keeps_the_first_chart_of_an_unchanged_guide_run(self):
        p, g, bars = strum_project()
        guide = chart_library(p)
        span = guide['spans'][1]
        guide['spans'][1:2] = [dict(span, end=720), dict(span, start=720, changed=False)]
        g['default_pattern_actions'].pop(0)
        root = ET.fromstring(render_row(p, bars[:1], True, guide_charts=guide))
        self.assertEqual(read_visible_strums(root, g)[1], [])
        self.assertEqual([(d.get('data-start-tick'), d.get('data-end-tick')) for d in root.iter(NS+'g')
                          if d.get('class') == 'chord-diagram'], [('480','960'), ('960','1257')])

    def test_variant_and_shared_measure_use_identical_expanded_columns(self):
        p, g, bars = strum_project(close=True)
        for n in list(g['notes']):
            g['notes'].append(dict(n, id='alt'+n['id'], start_tick=1920+n['start_tick'], end_tick=1920+n['end_tick']))
        layers = [[bar] for bar in bars]
        widths = set()
        for bar in bars:
            root = ET.fromstring(render_row(p, [bar], True, vocal_measures=layers))
            self.assertEqual(read_visible_strums(root, g)[1], [])
            widths.update(n.get('width') for n in root.iter(NS+'svg') if n.get('data-vocal-pass'))
        self.assertEqual(len(widths), 1)

    def test_missing_diagram_still_fails_closed(self):
        p, g, bars = strum_project()
        del g['fingering_diagrams'][1]
        root = ET.fromstring(render_row(p, bars[:1], True))
        self.assertEqual(len(read_visible_strums(root, g)[1]), 3)


def entry_source():
    p = score([], kind='vocal')
    v = p['accepted_vocal_project']
    v['first_source_meter_correction'] = {'version': 3}
    v['notation'] = dict(key={'label':'Eb:major'})
    old = dict(id='prior', start_tick=0, end_tick=480, root_pc=3, bass_pc=3, name='Eb',
               quality='', pitch_classes=[3, 7, 10])
    chord = dict(old, id='new', start_tick=480, end_tick=1920, phrase_id='phrase')
    phrase = dict(id='phrase', start_tick=480, end_tick=1920, action='arrange')
    shared = dict(timing=v['timing'], statistics=v['statistics'], harmony=[old, chord],
                  sections=[dict(kind='interlude', start_tick=0, end_tick=337),
                            dict(kind='vocal', start_tick=337, end_tick=1920)],
                  input_binding={}, instrumental_melody=[],
                  phrase_harmony_plan=dict(beat_boundary_version=1, phrases=[phrase]))
    held = dict(id='held', start_tick=360, end_tick=720, pitch_midi=51, string=5, fret=3,
                finger=1, role='harmony', chord_id='prior', section='vocal', velocity=72,
                onset_origin='source_local_flux_recovery')
    support = dict(held, id='support', start_tick=720, end_tick=1920, chord_id='new',
                   pitch_midi=58, string=3, fret=0)
    guitar = dict(configuration=dict(capo_fret=3), instrument='guitar', notes=[held, support],
                  adjustments=[], attack_events=[], hand_positions=[])
    return shared, v, guitar


def perform_entry(shared, vocal, guitar):
    release_ordinary_boundary_tails(shared, {'guitar': guitar}, first_source=True)
    fixed = [n for n in guitar['notes'] if not ordinary(shared, n)]
    plans = [dict(pattern_id='meter_basic_arpeggio', start_tick=480, end_tick=1920)]
    generated, events, rows, _ = generate_slots(shared, vocal, guitar, guitar['configuration'],
                                                plans, fixed, 1, repair_entry_chords={'new'})
    return repair_guitar(shared, vocal, guitar, fixed, generated, events, rows)


class EntryTests(unittest.TestCase):
    def make_entry(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        shared, vocal, raw = entry_source()
        plan = shared.pop('phrase_harmony_plan')
        # 仅替代声学输入生成的原型，实际配方、缩编、来源写入和重放均执行生产代码。
        initial = patch('accompaniment_arrange.arrange_guitar', side_effect=lambda *args: deepcopy(raw))
        initial.start()
        self.addCleanup(initial.stop)
        g = _arrange_phrase_guitar(shared, vocal, capo=3, provisional_vocal=True, fixed_capo=True,
                                   voice_context=dict(folder=folder.name, tracks=[]))
        self.assertEqual(g['guitar_voice_plan']['articulation']['input_notes'], [])
        self.assertTrue(require_voice_plan(shared, vocal, g)['valid'])
        shared['phrase_harmony_plan'] = plan
        return shared, vocal, g

    def test_same_string_fret_pitch_entry_and_independent_replay(self):
        shared, vocal, g = self.make_entry()
        held = deepcopy(g['notes'][0])
        self.assertEqual(g['configuration']['vocal_entry_handover_version'], 2)
        self.assertEqual(perform_entry(shared, vocal, g)[-1], [])
        self.assertEqual(g['notes'][0], dict(held, end_tick=480))
        attacks = [n for n in g['notes'] if n['start_tick'] == 480]
        self.assertEqual([(n['role'], n['pitch_midi'], n['string'], n['fret']) for n in attacks],
                         [('bass', 51, 5, 3)])
        self.assertNotIn('entry_bass_refingering', attacks[0])
        release, = g['continuous_boundary_releases']
        self.assertTrue(release['requires_review'])
        self.assertEqual(release['prototype_role'], 'harmony')
        self.assertEqual(release['vocal_entry_handover_version'], 2)
        self.assertEqual(validate_vocal_entry_handover(shared, vocal, g)['handover_count'], 1)
        from guitar_voice_reduction import _replay
        _replay.cache_clear()
        self.assertTrue(require_voice_plan(shared, vocal, g)['valid'])

    def test_real_pulse_bass_validation_after_position_repair(self):
        from phrase_harmony_arrange import apply_phrase_harmony
        from phrase_harmony_plan import shared_fingerprint, vocal_fingerprint, POLICY
        from score_export import key_definition
        s, v, g = self.make_entry()
        phrase = s.pop('phrase_harmony_plan')['phrases'][0]
        phrase['progression'] = [dict(offset_tick=0, duration_ticks=1440, root_degree_pc=0,
                                      quality='', bass_pc=3, name='Eb')]
        for chord in s['harmony']:
            chord['key'] = key_definition('Eb:major')
        s['method'] = dict(bass_line_policy_version=1)

        def plan(shared, vocal):
            return dict(beat_boundary_version=1, phrases=[phrase], families=[], version=POLICY['version'],
                        source_shared_sha256=shared_fingerprint(shared), source_vocal_sha256=vocal_fingerprint(vocal),
                        arranged_harmony=deepcopy(shared['harmony']))

        # 下一拍合拨需要一品。若低音被迫改到六弦八品，真实换把检查会撤掉入口拍。
        slots = [dict(pattern_id='pinch_4_4_quarters', phase_tick=0, start_tick=480, end_tick=1920)]
        with patch('phrase_harmony_arrange.build_phrase_harmony', side_effect=plan), \
             patch('phrase_harmony_arrange.rhythm_plans', return_value=slots):
            locked = dict(g, manual_locked_note_ids=['held'])
            with self.assertRaisesRegex(ValueError, 'performed_chord_entry_not_pulse_bass'):
                apply_phrase_harmony(s, v, {'guitar': locked})
            shared, arrangements, check = apply_phrase_harmony(s, v, {'guitar': g})
        actual = arrangements['guitar']
        self.assertTrue(check['valid'])
        self.assertTrue(require_voice_plan(shared, v, actual)['valid'])
        self.assertEqual([(n['string'], n['fret']) for n in actual['notes'] if n['start_tick'] == 480], [(5, 3)])
        self.assertEqual(actual['right_hand_patterns']['playability_fallbacks'], [])

    def test_bound_source_and_actual_attack_must_agree(self):
        s, v, g = self.make_entry()
        perform_entry(s, v, g)
        for mutate in (
            lambda a: a['notes'][0].update(end_tick=481),
            lambda a: a['notes'][0].update(locked=True),
            lambda a: a['notes'][1].update(fret=4),
            lambda a: a['notes'][1].update(pitch_midi=63),
            lambda a: a['notes'][1].update(string=6),
            lambda a: a['notes'].pop(1),
            lambda a: a['notes'].append(dict(a['notes'][1], id='duplicate')),
            lambda a: a['continuous_boundary_releases'].clear(),
            lambda a: a['continuous_boundary_releases'][0].update(old_end_tick=800),
            lambda a: a['vocal_entry_prototype_source']['notes'][0].update(start_tick=350),
            lambda a: a['vocal_entry_prototype_source']['policy'].update(minimum_note_ticks=1),
            lambda a: a['configuration'].update(vocal_entry_handover_version=1),
            lambda a: a['guitar_voice_plan'].update(vocal_entry_handover_version=1),
            lambda a: a['guitar_voice_plan'].update(source_sha256='invalid'),
        ):
            trial = deepcopy(g)
            mutate(trial)
            with self.subTest(mutation=mutate.__code__.co_firstlineno), self.assertRaises(ValueError):
                validate_vocal_entry_handover(s, v, trial)

    def test_protects_leads_shared_voices_locks_and_unbound_harmony(self):
        s, _, g = self.make_entry()
        original = g['notes'][0]
        for changes in (dict(source_melody_id='lead'), dict(source_request_pitch_midi=51),
                        dict(voice_realization_group='pair'), dict(source_voice_id='voice'),
                        dict(voice_source_claim_ids=['part']), dict(source_request_ids=['request']),
                        dict(locked=True), dict(user_locked=True), dict(lock_fingering=True),
                        dict(generated_companion_chord_pitch_classes=[]), dict(section='interlude')):
            trial = dict(original, **changes)
            with self.subTest(changes=changes):
                self.assertIsNone(_fresh_entry_release(s, g, trial, [480], {'held': trial}, 'source'))
        for key in ('core_ids', 'locked_ids'):
            locked = deepcopy(g)
            locked['guitar_voice_plan']['articulation'][key] = ['held']
            with self.subTest(key=key):
                self.assertIsNone(_fresh_entry_release(s, locked, original, [480], {'held':original}, 'source'))

    def test_handover_on_barline_protects_the_held_note_and_new_bass(self):
        p = pattern_project(3)
        g = p['arrangements']['guitar']
        g['readable_harmony'] = [dict(g['readable_harmony'][0], end_tick=5760)]
        g['notes'][0].update(start_tick=1800, end_tick=1920)
        g['continuous_boundary_releases'] = [dict(note_id=g['notes'][0]['id'], original_attack_tick=1800,
                                                 new_end_tick=1920, vocal_entry_handover_version=2)]
        selected, exceptions = patterns._editable_bars(p, patterns.section_blocks(p))
        self.assertEqual(selected, {3})
        self.assertEqual([r['measure'] for r in exceptions], [1, 2])

    def test_harmony_does_not_inherit_the_bass_change_exception(self):
        shared, _, g = self.make_entry()
        shared['method'] = dict(automatic_bass_change_entries=['new'])
        note = g['notes'][0]
        for change in (dict(start_tick=361), dict(end_tick=480), dict(string=6, fret=8),
                       dict(fret=4), dict(pitch_midi=55, fret=7)):
            trial = dict(note, **change)
            with self.subTest(change=change):
                self.assertIsNone(_fresh_entry_release(shared, g, trial, [480], {'held':trial}, 'source'))

    def test_version_one_binds_only_bass_and_retains_its_record_shape(self):
        s, _, g = entry_source()
        g['configuration']['vocal_entry_handover_version'] = 1
        held = g['notes'][0]
        held['generated_companion_chord_pitch_classes'] = [3, 7, 10]
        bass = dict(held, id='bass', role='bass')
        g['notes'].append(bass)
        bind_vocal_entry_prototype(s, g)
        self.assertEqual(g['vocal_entry_prototype_source']['notes'], [bass])
        self.assertIsNone(_fresh_entry_release(s, g, held, [480], {'held': held}, 'source'))
        release = _fresh_entry_release(s, g, bass, [480], {'bass': bass}, 'source')
        self.assertEqual(release['vocal_entry_handover_version'], 1)
        self.assertNotIn('prototype_role', release)
        self.assertNotIn('fret', release)


if __name__ == '__main__':
    unittest.main()
