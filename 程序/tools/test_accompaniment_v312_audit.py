"""Permanent audits for the opt-in guitar policy and historical score replay."""
from collections import defaultdict
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

from accompaniment_observations_v38 import US
from accompaniment_plan_v38 import KEY
from accompaniment_plan_v312 import local_guitar_picking
from default_guitar_realization import _windows, solve_default_fingers
import default_guitar_song_plan_v28 as guitar9
from guitar_harmony_coverage import assess
from guitar_rhythm_beams import rhythm_symbol
from instrumental_techniques import plan_instrumental_techniques_v2
from piano_original_v38 import _channel, material, verify_guitar_projection, verify_source_note
from piano_v2_source import guitar_source_actions
from test_accompaniment_v310 import clock_at
from test_accompaniment_v312_wave1 import BAR, adapted_fixture, assignments, detail, group
from test_accompaniment_v311_wave1 import observation
from test_accompaniment_v39 import piano_fixture, window
from test_harmony_v2_round3 import fixture, note


def picking_note(ident, string, fret, start, end, grid, *, finger=0, role='harmony', **options):
    return note(ident, string, fret, start=start, end=end, finger=finger, role=role,
                section='vocal', source='default_right_hand_v2', chord_id='g/B',
                picking_measure=1, picking_grid=grid, picking_stop_tick=BAR, hand_position=1, **options)


def picking_fixture(second_tick):
    clock, project, guitar, snapshot, gate = adapted_fixture(count=1)
    guitar['notes'] = [picking_note('one', 3, 0, 0, 120, 120, source_picking_ref=101,
                                  arrangement_origin='source_picking', arrangement_role='chord'),
                      picking_note('two', 4, 0, second_tick, second_tick + 120, 120, source_picking_ref=102,
                                  arrangement_origin='source_picking', arrangement_role='chord')]
    guitar9.rebuild_picking_actions(guitar)
    project['shared_analysis']['harmony_windows'] = []
    return clock, project, guitar, snapshot, gate


class SearchAudit(TestCase):
    def test_confirmed_picking_survives_pinches_and_a_sustained_pad(self):
        picking = dict(non_pad_coverage=.62, cluster_count=16, beat_span=1., ge2_clusters=10,
                       continuous_picking=True)
        bar = dict(leader='guitar', style='strum', guitar_backing=picking)
        self.assertTrue(local_guitar_picking(bar))
        self.assertTrue(local_guitar_picking(dict(bar, leader='strings_ensemble')))
        self.assertFalse(local_guitar_picking(dict(bar, leader='piano')))
        self.assertFalse(local_guitar_picking(dict(bar, confirmed_strum=True)))
        self.assertFalse(local_guitar_picking(bar, dict(strong_drums=True)))
        self.assertFalse(local_guitar_picking(dict(bar, leader='strings_ensemble',
                                                   guitar_backing=dict(picking, continuous_picking=False))))

    def test_search_updates_time_at_every_frame(self):
        groups = [group(0, [68], length=60), group(60, [70], length=60)]
        filtered = {g['tick']: g['rows'] for g in groups}
        def options(g, rows, limit, span):
            yield g, ((1, rows[0]['pitch'] - 64),), 0.
            yield dict(g, rows=[]), (), 10.

        config = dict(maximum_fretted_span=1)
        with patch.object(guitar9, '_variants', side_effect=options):
            quick = guitar9._best_path(groups, filtered, clock_at(.50, 1), config, (), {}, ())
            relaxed = guitar9._best_path(groups, filtered, clock_at(1.40, 1), config, (), {}, ())
        self.assertTrue(guitar9._fret_jump_ok([4], [6], .0625, 12))
        self.assertEqual(len(quick), 1)
        self.assertEqual(len(relaxed), 2)

    def test_confirmed_sweeping_window_survives_masking_without_forcing_picking(self):
        _, _, _, snap, _ = adapted_fixture(count=2)
        plan = snap['plan']
        rows = assignments(plan['bars'])
        for b in rows:
            b.update(realization_kind='transcribed_strum', continuity_reason='accepted_transcription')
        plan['bars'][0].update(leader='strings_ensemble', strong_drums=True)
        choices = guitar9.select_modes(rows, plan, detail((1, 2)), [])
        self.assertEqual(choices[1], ('transcribed_strum', 'accepted_transcription'))
        self.assertEqual(choices[2][0], 'template')

    def test_strum_reference_and_ordinary_edit_windows_are_independent(self):
        p = fixture(2)
        shape = dict(at=0, end_at=BAR, root_pc=0, sounding_name='C', frets={5:3, 4:2, 3:0})
        p['harmony_v2'] = dict(measures=[dict(window(i*BAR, (i+1)*BAR), events=[shape]) for i in range(2)])
        p[KEY] = dict(plan=dict(version=6, bars=[dict(measure=i, leader='strings_ensemble', style='other')
                                                for i in (1, 2)], recovery_events=[dict(measure=2)]))
        p['arrangements']['guitar']['notes'] = [note('crossing', 5, 3, start=2*BAR-240, end=2*BAR+120,
                                                     section='vocal')]
        self.assertEqual(list(_windows(p, precise=True)), [])
        reference, = _windows(p, precise=True, strum_reference=True)
        self.assertEqual((reference[0]['measure'], reference[0]['ranges']), (2, [[BAR, 2*BAR]]))


def measured_picking(phrase, *, links=()):
    clock = clock_at(.60, 1)
    rows = [observation(clock, i, start, pitch, length) for i, (start, pitch, length) in enumerate(phrase)]
    _, project, guitar, snapshot, gate = adapted_fixture(rows, count=1)
    plan = snapshot['plan']
    bar, = plan['bars']
    bar.update(leader='guitar', style='picking', picking_grid=60, strong_drums=False,
               guitar_backing=dict(non_pad_coverage=.8, cluster_count=6, beat_span=.75))
    plan.update(guitar_onsets=[dict(observation_ref=r['id'], measure=1, pitch=r['pitch'],
                                   start_tick=r['start_tick'], end_tick=r['end_tick'], source_start_us=r['start_us'])
                               for r in rows],
                recovery_events=[], replaced_noisy_ids=[], legato_candidates=list(links),
                terminal_start_tick=BAR)
    gate.update(timeline_v38=[window(0, BAR, state='active')], terminal_start_us=2_400_000)
    right_hand = guitar['default_right_hand_plan']
    right_hand['bar_assignments'] = [
        dict(assignments([bar])[0], realization_kind='source_picking', pattern_id='SOURCE_PICKING')]
    _, notes = guitar9._play(project, right_hand, [(0, BAR)], gate=gate)
    guitar['notes'] = notes
    guitar9.rebuild_picking_actions(guitar)
    solve_default_fingers(guitar, clock.project)
    plan_instrumental_techniques_v2(project)
    return clock, guitar, snapshot, gate


class AcousticRhythm(TestCase):
    def test_projected_guitar_at_rounded_barline_respects_preceding_rest(self):
        for bpm, grid in ((110, 120), (70, 60)):
            clock = clock_at(60 / bpm, 2)
            edge_us = round(clock.seconds(BAR) * US)
            self.assertLess(clock.tick(edge_us / US), BAR)
            rest = window(0, BAR, state='ambient_rest')
            gate = dict(timeline_v38=[rest, window(BAR, 2 * BAR, state='active')],
                        rest_intervals=[rest], allowed_onset_intervals=[])
            for protocol in (8, 9):
                for offset in (0, -1):
                    with self.subTest(bpm=bpm, grid=grid, protocol=protocol, offset_us=offset):
                        observed = observation(clock, 1, BAR, 55, grid, start_us=edge_us + offset)
                        hit = dict(id='picked', start_tick=BAR, action_span_ticks=grid,
                                   pattern_id='SOURCE_PICKING', realization_kind='source_picking',
                                   projection_kind='right_hand_picking', picking_grid=grid,
                                   pitches=[55], velocities=[66], strings=[3], evidence_refs=[1],
                                   note_sources=[dict(note_id='played', pitch_midi=55,
                                                      end_tick=BAR + grid, source_picking_ref=1)])
                        source, form = piano_fixture(clock, [observed], actions=[hit], gate=gate)
                        snapshot = source.accompaniment_v38
                        snapshot['version'] = protocol
                        plan = snapshot['plan']
                        for bar in plan['bars']:
                            bar['picking_grid'] = grid
                        plan.update(guitar_onsets=[dict(observation_ref=1, measure=2, pitch=55, start_tick=BAR,
                                                       end_tick=BAR + grid, source_start_us=observed['start_us'])],
                                    replaced_noisy_ids=[], recovery_events=[], legato_candidates=[])
                        if offset == 0:
                            notes, _ = material(source, form)
                            played, = notes
                            self.assertEqual((played['on_tick'], played['written_end_tick'], played['source_id']),
                                             (BAR, BAR + grid, 'action/picked'))
                            self.assertTrue(verify_source_note(source, played))
                        else:
                            with self.assertRaisesRegex(ValueError, '休止门控'):
                                material(source, form)

    def test_play_preserves_fine_slots_dotted_gaps_and_acoustic_tails(self):
        phrase = [(0, 40, 960), (60, 64, 120), (240, 67, 120), (420, 64, 60), (480, 67, 120)]
        clock, guitar, snapshot, gate = measured_picking(phrase)
        actions = guitar['default_pattern_actions']
        self.assertEqual([e['start_tick'] for e in actions], [0, 60, 240, 420, 480])
        self.assertEqual([e['action_span_ticks'] for e in actions[:4]], [60, 180, 180, 60])
        self.assertEqual({e['picking_grid'] for e in actions}, {60})
        self.assertEqual(rhythm_symbol(actions[1]['action_span_ticks'])[1], 1)
        self.assertEqual([(n['start_tick'], n['pitch_midi'], n['end_tick']) for n in guitar['notes']],
                         [(start, pitch, start + length) for start, pitch, length in phrase])
        guitar9.verify_picking(guitar, snapshot, gate, clock)
        for table in (guitar['notes'], guitar['default_pattern_actions'], guitar['attack_events'],
                      guitar['default_right_hand_plan']['bar_assignments']):
            first = table[0]
            value = first.pop('picking_grid')
            with self.assertRaises(ValueError):
                guitar9.verify_picking(guitar, snapshot, gate, clock)
            first['picking_grid'] = value

    def test_sixty_tick_technique_stays_on_its_original_onset_in_both_scores(self):
        edge = dict(id='legato_1_2', measure=1, from_ref=1, to_ref=2, from_pitch=64, to_pitch=67,
                    kind='hammer_on', evidence=dict(pluck_transient_ratio=.2))
        clock, guitar, snapshot, gate = measured_picking(
            [(0, 40, 960), (180, 64, 60), (240, 67, 120), (420, 64, 120)], links=[edge])
        technique, = guitar['instrumental_techniques']
        self.assertEqual((technique['kind'], technique['start_tick'], technique['target_tick']),
                         ('hammer_on', 180, 240))
        self.assertFalse(any(technique['to_note_id'] in e['note_ids'] for e in guitar['attack_events']))
        guitar9.verify_picking(guitar, snapshot, gate, clock)
        actions = guitar_source_actions(guitar, precise=True)
        verify_guitar_projection(snapshot, actions, gate, clock, guitar=guitar)
        self.assertEqual([e['start_tick'] for e in actions], [0, 180, 240, 420])
        self.assertEqual(actions[2]['projection_kind'], 'left_hand_legato')
        self.assertEqual(_channel(dict(leader='guitar'), actions, protocol=9, tick=240), 'guitar_picking')
        changed = deepcopy(actions)
        changed[2]['start_tick'] += 60
        with self.assertRaisesRegex(ValueError, '起音、音高或恢复引用'):
            verify_guitar_projection(snapshot, changed, gate, clock)

    def test_piano_rejects_adapted_note_disguised_as_a_source_attack(self):
        clock, guitar, snapshot, gate = measured_picking([(0, 40, 120), (60, 64, 120)])
        adapted = guitar['notes'][1]
        adapted['piano_to_guitar_ref'] = 'piano_observation'
        actions = guitar_source_actions(guitar, precise=True)
        self.assertEqual([e['start_tick'] for e in actions], [0])
        verify_guitar_projection(snapshot, actions, gate, clock, guitar=guitar)


class HarmonyCoverage(TestCase):
    def test_modern_sounding_inversion_and_early_source_change(self):
        p = fixture()
        g = p['arrangements']['guitar']
        first = dict(window(0, 960), id='c', name='C', root_pc=0, bass_pc=0,
                     quality='', pitch_classes=[0, 4, 7])
        second = dict(window(960, BAR), id='g/B', name='G/B', root_pc=7, bass_pc=11,
                      quality='sus4', pitch_classes=[7, 0, 2])
        g.update(default_right_hand_policy_version='v2.8', readable_harmony=[first, second],
                 notes=[note('low', 5, 3, start=0, end=480, section='vocal'),
                        note('third', 4, 2, start=0, end=480, section='vocal'),
                        note('inversion', 5, 2, start=480, end=BAR, section='vocal'),
                        note('sus', 2, 1, start=480, end=BAR, section='vocal'),
                        note('root', 3, 0, start=480, end=BAR, section='vocal')])
        self._coverage_actions(g)
        p['shared_analysis']['harmony'] = [dict(first,end_tick=480), dict(second,start_tick=480)]
        report = assess(p)
        self.assertEqual((report['checked_windows'], report['windows'][1]['start_tick']), (2, 480))
        self.assertTrue(report['passed'])
        g['notes'].append(note('wrong_bass', 6, 3, start=480, end=BAR, section='vocal'))
        self.assertFalse(assess(p)['windows'][1]['bass_passed'])

    def test_legacy_stable_pattern_retains_its_output_contract(self):
        p = fixture()
        g = p['arrangements']['guitar']
        g['readable_harmony'] = [dict(window(0, BAR), id='c', name='C', root_pc=0, bass_pc=0,
                                     quality='', pitch_classes=[0, 4, 7])]
        g['notes'] = [note('bass', 5, 3, stable_vocal_pattern_id='legacy'),
                      note('third', 4, 2, stable_vocal_pattern_id='legacy')]
        p['shared_analysis'].setdefault('harmony', [])
        report = assess(p)
        self.assertEqual(report['policy']['version'], 1)
        self.assertEqual(report['checked_windows'], 1)
        self.assertTrue(report['passed'])

    def test_current_chord_omits_third_only_with_source_evidence(self):
        _, p, g, _, _ = picking_fixture(360)
        chord = dict(window(0, BAR), id='g', name='G', root_pc=7, quality='', bass_pc=7, pitch_classes=[2, 7, 11])
        g['readable_harmony'] = [chord]
        g['notes'] = [note('g', 6, 3, start=0, end=480, section='vocal')]
        self._coverage_actions(g)
        p['shared_analysis']['harmony'] = [chord]
        self.assertEqual(assess(p)['windows'][0]['missing_pitch_classes'], [11])
        p['shared_analysis']['harmony'] = [dict(chord, quality='5', pitch_classes=[2, 7])]
        self.assertEqual(assess(p)['windows'][0]['source_omitted_thirds'], [11])
        self.assertTrue(assess(p)['passed'])

    @staticmethod
    def _coverage_actions(g):
        groups = defaultdict(list)
        for n in g['notes']:
            groups[n['start_tick']].append(n['id'])
        g['default_pattern_actions'] = [dict(id=f'a{t}', start_tick=t, note_ids=ids,
                                           action_span_ticks=120, kind='pluck') for t, ids in sorted(groups.items())]


class ReplayAudit(TestCase):
    def test_clarity_uses_the_same_ordered_accumulation_as_protocol_eight(self):
        from guitar_phrase_correspondence import _clarity

        rows = [dict(id=i, slot_tick=t, start_us=1000*t, pitch=48+i, band_db=-32.,
                     contrast_db=6., views=['a','b','c'], rise_db=rise)
                for i, (t, rise) in enumerate(zip((0, 240, 480), (1.e16, 1., -1.e16)))]
        route = dict(guitar_backing=dict(pad_share=0.), leader='guitar')
        result = _clarity(rows, rows, route, {}, 0, 960, 480, strings_share=0.)
        self.assertEqual(result['mean_rise_db'], 0.)

    def test_bound_spacing_rebuilds_music_without_local_font_metrics(self):
        from default_guitar_song_plan_v27 import replay_final_spacing

        _, project, guitar, snap, _ = picking_fixture(240)
        snap['observations']['events'].append(dict(id=102))
        omissions = [dict(measure=1, start_tick=240, reason='print_spacing', evidence_refs=[102])]
        suspect = [dict(omissions[0], evidence_refs=[123456])]
        with patch('default_guitar_song_plan_v27._print_geometry', side_effect=AssertionError('local layout')):
            with self.assertRaisesRegex(ValueError, '观测引用'):
                replay_final_spacing(project, snap, suspect, [])
            self.assertEqual(len(guitar['notes']), 2)
            replay_final_spacing(project, snap, omissions, [])
        self.assertEqual([n['id'] for n in guitar['notes']], ['one'])
        self.assertEqual(guitar['default_right_hand_plan']['picking_spacing_omissions'], omissions)
        self.assertEqual([e['start_tick'] for e in guitar['attack_events']], [0])


class TechniqueAudit(TestCase):
    def test_resolving_fingers_keeps_an_effective_slide_at_its_original_ticks(self):
        from guitar_finger_continuity import validate_finger_continuity
        from guitar_performance_actions import effective_techniques

        clock, _, guitar, _, _ = picking_fixture(360)
        a = picking_note('a', 3, 3, 0, 240, 60, finger=2, source_picking_ref=1,
                         arrangement_origin='source_picking', arrangement_role='technique')
        b = picking_note('b', 3, 5, 240, 360, 60, finger=2, source_picking_ref=2,
                         arrangement_origin='source_picking', arrangement_role='technique',
                         articulation_origin='left_hand_legato', articulation_ref='slide')
        guitar['notes'] = [a, b]
        slide = dict(id='slide', kind='slide', from_note_id='a', to_note_id='b', string=3,
                     from_fret=3, to_fret=5, from_finger=2, to_finger=2, start_tick=0, target_tick=240,
                     right_hand_reattack=False, source_legato_ref='acoustic')
        guitar['instrumental_techniques'] = [slide]
        guitar9.rebuild_picking_actions(guitar)
        self.assertEqual(effective_techniques(guitar), [slide])
        self.assertFalse(solve_default_fingers(guitar, clock.project))
        self.assertEqual(effective_techniques(guitar), [slide])
        self.assertEqual(guitar['attack_events'][0]['note_ids'], ['a'])
        self.assertTrue(validate_finger_continuity(guitar, clock.project)['valid'])

    def test_omission_prefers_inner_voice_then_unlinks_the_surviving_target(self):
        _, _, guitar, _, _ = picking_fixture(360)
        a = picking_note('a', 2, 1, 0, 240, 120, finger=1, source_picking_ref=1,
                         arrangement_origin='source_picking', arrangement_role='technique')
        b = picking_note('b', 2, 3, 240, 360, 120, finger=3, source_picking_ref=2,
                         arrangement_origin='source_picking', arrangement_role='technique',
                         articulation_origin='left_hand_legato', articulation_ref='link')
        c = picking_note('inside', 3, 0, 0, 120, 120, source_picking_ref=3,
                         arrangement_origin='source_picking', arrangement_role='decoration')
        guitar['notes'] = [a, c, b]
        guitar['instrumental_techniques'] = [dict(id='link', kind='hammer_on', from_note_id='a', to_note_id='b',
            from_fret=1, to_fret=3, from_finger=1, to_finger=3, start_tick=0, target_tick=240,
            string=2, right_hand_reattack=False, source_legato_ref='acoustic')]
        guitar9.rebuild_picking_actions(guitar)
        self.assertTrue(guitar9.omit_unplayable(guitar, 0))
        self.assertEqual([n['id'] for n in guitar['notes']], ['a','b'])
        self.assertTrue(guitar9.omit_unplayable(guitar, 0))
        self.assertEqual(guitar['instrumental_techniques'], [])
        self.assertNotIn('articulation_ref', b)
        self.assertNotIn('pending_legato', b)
        self.assertEqual(guitar['attack_events'][0]['note_ids'], ['b'])


class HarmonyAudit(TestCase):
    def test_legacy_v27_keeps_version_one_and_manual_selection_recomputes_v28(self):
        from test_guitar_performance_actions import fixture, choose_second
        from guitar_pattern_selection import assess_selection

        project, guitar, _ = fixture()
        guitar['default_right_hand_policy_version'] = 'v2.7'
        guitar['notes'][0]['stable_vocal_pattern_id'] = 'reference'
        project['shared_analysis']['harmony'] = deepcopy(guitar['readable_harmony'])
        self.assertEqual(assess(project)['policy']['version'], 1)
        guitar['default_right_hand_policy_version'] = 'v2.8'
        guitar['default_right_hand_plan']['policy_version'] = 'v2.8'
        project['guitar_harmony_coverage'] = {'stale': True}
        chosen = choose_second(project)
        actual = chosen['guitar_harmony_coverage']
        self.assertEqual(actual, assess(chosen))
        self.assertEqual(actual['policy']['version'], 2)
        self.assertGreater(actual['checked_windows'], 0)
        chosen['guitar_harmony_coverage']['checked_windows'] += 1
        self.assertIn('selection_harmony_coverage_changed', assess_selection(chosen, project)['errors'])

    def test_carried_sound_is_checked_in_the_next_chord_and_omission_is_local(self):
        p = fixture()
        g = p['arrangements']['guitar']
        first = dict(window(0, 480), id='c1', name='C', root_pc=0, bass_pc=0, quality='', pitch_classes=[0,4,7])
        later = dict(first, id='c2', start_tick=480, end_tick=BAR)
        g.update(default_right_hand_policy_version='v2.8', readable_harmony=[first, later],
                 notes=[note('held', 5, 3, start=0, end=BAR, section='vocal')])
        g['default_pattern_actions'] = [dict(id='one', kind='pluck', start_tick=0, action_span_ticks=480, note_ids=['held'])]
        p['shared_analysis']['harmony'] = [dict(first, end_tick=240, quality='5', pitch_classes=[0,7]),
                                         dict(first, start_tick=240, end_tick=BAR)]
        p['instrumental_arrangement_v2'] = dict(replay=dict(evidence=dict(gate=dict(
            timeline_v38=[window(0, 960, state='active'), window(960, BAR, state='ringout')]))))
        report = assess(p)
        self.assertEqual([(n['start_tick'],n['end_tick'],n['missing_pitch_classes']) for n in report['windows']],
                         [(0,240,[]), (240,480,[4]), (480,960,[4])])

    def test_early_change_requires_matching_characteristic_notes(self):
        from guitar_harmony_coverage import _early_change

        c = clock_at(.60, 1)
        outgoing = dict(window(0,960), root_pc=0, bass_pc=0, quality='', pitch_classes=[0,4,7])
        incoming = dict(window(960,BAR), root_pc=7, bass_pc=7, quality='', pitch_classes=[7,11,2])
        minor = dict(incoming, start_tick=480, quality='m', pitch_classes=[7,10,2])
        bars = c.project['timing']['measure_timeline']
        self.assertEqual(_early_change(outgoing, incoming, [minor], bars), 960)
        self.assertEqual(_early_change(outgoing, incoming, [dict(incoming,start_tick=480)], bars), 480)
