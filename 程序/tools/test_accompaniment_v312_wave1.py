"""Wave 1 contracts for the opt-in protocol 9, using synthetic observations."""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import gzip
import json
import os

import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
from accompaniment_arrange import TUNING
from accompaniment_observations_v38 import US
from accompaniment_observations_v311 import LOW_MIDI, SHAPE, pack_contours
import accompaniment_plan_v38 as shared
import accompaniment_plan_v312 as protocol9
import accompaniment_policy as policy
from default_guitar_realization import solve_default_fingers
from default_guitar_song_plan_v27 import solve_phrase_v27
import default_guitar_song_plan_v28 as guitar9
from guitar_finger_continuity import follow_fret_contacts, validate_finger_continuity
from guitar_performance_actions import validate_effective_bindings
from piano_original_v38 import _channel, material, verify_source_note
from piano_v2_source import guitar_source_actions
from test_accompaniment_v39 import piano_fixture, window
from test_accompaniment_v310 import clock_at
from test_accompaniment_v311_wave1 import BAR, RATE, extract, observation, sound
import test_default_guitar_strum_replay as pipeline
from test_harmony_v2_round3 import fixture, note


def foreground_fixture(upper, accepted, clock, acoustic=None):
    low = [observation(clock, t // 240, t, (43, 50, 47)[t // 240 % 3], 195)
           for t in range(0, clock.total_ticks, 240)]
    rows = low + list(upper)
    region = window(0, clock.total_ticks, clock, state='active', kind='interlude',
                    section_id='interlude', section_status='analyzed_active')
    gate = dict(timeline_v38=[region], rest_intervals=[], allowed_onset_intervals=[region],
                terminal_start_us=round(clock.seconds(clock.total_ticks) * US), quiet_us=[])
    src, _ = piano_fixture(clock, rows, gate=gate, sections=[region])
    src.polyphonic_ir['sections'] = [region]
    plan = dict(src.accompaniment_v38['plan'], attacks=[r['id'] for r in low] + list(accepted),
                halves=[], phrases=[], clock_digest='synthetic')
    return src, dict(src.accompaniment_v38, version=9, plan=plan, acoustic_v311=acoustic or {}), gate


def contour_data(clock, pitch, *, early_only=False):
    matrices, metrics = [], []
    for b in clock.project['timing']['measure_timeline']:
        a, z = b['start_tick'], b['end_tick']
        band = np.full(SHAPE, -76, dtype=np.int8)
        for j in range(SHAPE[1]):
            if not early_only or (a == 0 and j < 5):
                band[pitch - LOW_MIDI, j] = -42
        matrices.append(band)
        metrics.append(dict(measure=b['number'], slice_edges_us=[
            round(clock.seconds(a + (z - a) * j / SHAPE[1]) * US) for j in range(SHAPE[1] + 1)]))
    return dict(bar_cqt_db=pack_contours(matrices), bar_metrics=metrics)


def group(tick, pitches, *, capo=0, length=120, strong=True, strings=None):
    return dict(tick=tick, chord=dict(frets=strings or {}), capo=capo, measure=1, picking_grid=120,
                realization_kind='source_picking',
                rows=[dict(id=i + tick, pitch=p, original_pitch=p, end_tick=tick + length,
                           views=['a', 'b'] if strong else ['a'], contrast_db=6 if strong else 2,
                           band_db=-41, rise_db=8 if strong else 1, verified_attack=strong,
                           tone_role='melody' if strong else 'decoration')
                      for i, p in enumerate(pitches)])


def adapted_fixture(rows=None, *, count=4, intro=0):
    clock = clock_at(.60, count)
    project = fixture(count)
    project['accepted_vocal_project'] = clock.project
    sections = ([window(0, intro, clock, kind='intro')] if intro else []) + [
        window(intro, clock.total_ticks, clock, kind='vocal')]
    project['shared_analysis']['sections'] = sections
    chord = dict(at=0, end_at=BAR, chord_id='c', root_pc=0, sounding_name='C',
                 frets={1:0, 2:1, 3:0, 4:2, 5:3})
    project['harmony_v2'] = dict(measures=[dict(window(i * BAR, (i + 1) * BAR), events=[chord])
                                           for i in range(count)])
    if rows is None:
        rows = piano_observations(clock)
    record = extract(clock, project['shared_analysis'], rows, rows)
    plan = protocol9.build(clock.project, project['shared_analysis'], record, dict(peaks=[]))
    snapshot = project[shared.KEY] = dict(version=9, plan=plan, observations=dict(record, quiet_us=[]),
                                          acoustic_v311=record['acoustic_v311'])
    gate = guitar9._gate(snapshot)
    gate.update(rest_intervals=[], allowed_onset_intervals=[], texture_onset_intervals=[])
    g = project['arrangements']['guitar']
    right = dict(policy_version='v2.8', version=2, bar_assignments=[], arpeggio_bar_count=0, music_omissions=[])
    g.update(notes=[], attack_events=[], default_pattern_actions=[], hand_positions=[],
             fingering_diagrams=[], default_right_hand_plan=right, default_right_hand_policy_version='v2.8')
    return clock, project, g, snapshot, gate


def piano_observations(clock):
    phrase = [(0, 36), (0, 72), (240, 67), (480, 48), (480, 76),
              (840, 72), (960, 43), (960, 67), (1440, 64), (1680, 72)]
    return [observation(clock, i * len(phrase) + j, i * BAR + t, p, 170, 'piano')
            for i in range(clock.total_ticks // BAR) for j, (t, p) in enumerate(phrase)]


def assignments(bars, ranges=None):
    ranges = ranges or {}
    return [dict(b, meter='4/4', full=b['measure'] not in ranges,
                 ranges=ranges.get(b['measure'], [[b['start_tick'], b['end_tick']]]),
                 pattern_id='pattern', realization_kind='template') for b in bars]


def detail(numbers):
    return {n: dict(valid=True, onsets=[], rms=.1, guitar_share=.16, guitar_slots=[], slots=[],
                    chord_match=0., ge2=0, ge3=0, r2=0, r3=0, strong_drums=False) for n in numbers}


class Foreground(TestCase):
    def test_long_unattacked_pad_cannot_change_route_or_reserve_strings(self):
        c = clock_at(.60, 2)
        pad = observation(c, 1523, 120, 73, 2520, 'synth_pad')
        pad.update(views=['one'], band_db=-52.8, rise_db=-2.25)
        source, snapshot, gate = foreground_fixture([pad], [], c)
        fake = dict(event_id='pad', family='synth_pad', pitch_midi=73,
                    start_seconds=c.seconds(120), end_seconds=c.seconds(2640), verified_attack=True,
                    views=['one'])
        source.polyphonic_ir['lead_voice'] = [fake]
        prior = shared.bind_foreground(dict(snapshot, version=8), source.polyphonic_ir, deepcopy(gate), c)
        self.assertTrue(prior['plan']['foreground_phrases'])
        updated = shared.bind_foreground(snapshot, source.polyphonic_ir, gate, c)
        self.assertEqual(updated['plan']['foreground_phrases'], [])
        self.assertEqual(updated['plan']['bars'], snapshot['plan']['bars'])
        self.assertTrue(protocol9.rejected_foreground(fake, gate))
        p = fixture(2)
        p['accepted_vocal_project'] = c.project
        p[shared.KEY] = updated
        p['arrangements']['guitar']['notes'] = []
        self.assertEqual(guitar9.hard_protection(p, source.polyphonic_ir, gate), ([], set()))
        paths = guitar9.solve_phrase_v28([group(t, [43, 52, 60]) for t in range(240, 2640, 240)], c)
        self.assertEqual(len(paths), 10)
        self.assertTrue(all(f <= 5 for _, frets, _ in paths for _, f in frets))

    def test_verified_single_retains_real_attack_and_velocity(self):
        c = clock_at(.60, 2)
        key = observation(c, 2068, 120, 74, 1920, 'piano')
        key.update(rise_db=31.17, velocity=87, onset_strength=.71)
        source, snapshot, gate = foreground_fixture([key], [2068], c)
        phrase, = shared.bind_foreground(snapshot, source.polyphonic_ir, gate, c)['plan']['foreground_phrases']
        leads = []
        shared.guitar_foreground(leads, [], [phrase], [], measured=True)
        self.assertEqual((leads[0]['verified_attack'], leads[0]['velocity'], leads[0]['onset_strength']), (True, 87, .71))
        for changed in (dict(views=['one']), dict(contrast_db=4.4), dict(band_db=-65), dict(rise_db=2.9)):
            s, snap, g = foreground_fixture([dict(key, **changed)], [2068], c)
            self.assertFalse(shared.bind_foreground(snap, s.polyphonic_ir, g, c)['plan']['foreground_phrases'])

    def test_weak_motion_requires_an_independent_anchor(self):
        c = clock_at(.60, 2)
        anchor = observation(c, 500, 240, 75, 720, 'wind_brass')
        soft = observation(c, 501, 960, 72, 600, 'wind_brass')
        soft.update(rise_db=0.4)
        for accepted in ([500], []):
            s, snap, g = foreground_fixture([anchor, soft], accepted, c)
            lines = shared.bind_foreground(snap, s.polyphonic_ir, g, c)['plan']['foreground_phrases']
            self.assertEqual([n['verified_attack'] for p in lines for n in p['events']],
                             [True, False] if accepted else [])

    def test_full_sustain_and_harmonic_coverage(self):
        c = clock_at(.60, 2)
        pad = observation(c, 900, 0, 73, 2520, 'strings_ensemble')
        for early in (True, False):
            source, snap, gate = foreground_fixture([pad], [900], c, contour_data(c, 73, early_only=early))
            self.assertEqual(bool(shared.bind_foreground(snap, source.polyphonic_ir, gate, c)
                                  ['plan']['foreground_phrases']), not early)
        for step in (12, 19, 24):
            # The first low note begins before the high note. New plucks
            # renew its partials all the way across the high note.
            t = 120
            high = observation(c, 900, t, 73, 2520, 'strings_ensemble')
            lows = [observation(c, 950 + i, at, 73 - step, 485) for i, at in enumerate(range(0, 2600, 480))]
            source, snap, gate = foreground_fixture(lows + [high], [900, *(n['id'] for n in lows)], c,
                                                      contour_data(c, 73))
            result = shared.bind_foreground(snap, source.polyphonic_ir, gate, c)['plan']
            self.assertFalse(result['foreground_phrases'])
            self.assertIn('coupled_harmonic', {r['reason'] for r in result['foreground_rejections']})


class Routing(TestCase):
    def test_version_dispatch(self):
        self.assertEqual(policy.CURRENT, '3.12')
        self.assertEqual((policy.voice_for('3.12'), policy.right_hand_for('3.12'), policy.pure_strum_policy_for('3.12'),
                          policy.performance_protocol_for('3.12'), policy.shared_plan_version_for(9)),
                         ('3.3', 'v2.8', 4, 9, 6))
        for version in ('3.12', 'v2.8', 9):
            self.assertIs(policy.vocal_planner(version), guitar9)
            self.assertTrue(all(f(version) for f in (policy.uses_shared_plan, policy.uses_precise_plan,
                policy.uses_v310_plan, policy.uses_v311_plan, policy.uses_v312_plan, policy.is_vocal_right_hand)))

    def test_piano_continuity_and_partial_handoff(self):
        c, _, _, snapshot, gate = adapted_fixture(intro=BAR + 480)
        plan = snapshot['plan']
        bars = plan['bars']
        keys = protocol9.piano_keys(snapshot, c, gate)
        rows = assignments(bars[1:], {2:[[BAR+480, 2*BAR]], 4:[[3*BAR, 3*BAR+721]]})
        choices = guitar9.select_modes(rows, plan, detail((2, 3, 4)), keys)
        self.assertEqual(choices[2], ('piano_to_guitar', 'piano_handoff'))
        self.assertEqual([k for k, _ in choices.values()], ['piano_to_guitar'] * 3)
        plan['bars'][2]['routes']['piano']['coverage'] = .75
        self.assertEqual(guitar9.select_modes(rows, plan, detail((2, 3, 4)), keys)[3],
                         ('piano_to_guitar', 'piano_phrase_continuation'))
        plan['bars'][3]['routes']['piano']['coverage'] = .74
        self.assertEqual(guitar9.select_modes(rows, plan, detail((2, 3, 4)), keys)[4][0], 'template')

    def test_mixed_strum_and_drums_do_not_start_piano_adaptation(self):
        c, _, _, snapshot, gate = adapted_fixture()
        keys = protocol9.piano_keys(snapshot, c, gate)
        for fields, kind in ((dict(confirmed_strum=True), 'transcribed_strum'),
                             (dict(strong_drums=True), 'template'),
                             (dict(leader='guitar'), 'template'),
                             (dict(guitar_backing=dict(continuous_picking=True)), 'template')):
            plan = deepcopy(snapshot['plan'])
            for b in plan['bars']:
                b.update(fields)
            decisions = guitar9.select_modes(assignments(plan['bars']), plan, detail(range(1, 5)), keys)
            self.assertEqual({m for m, _ in decisions.values()}, {kind})

    def test_isolated_drop_between_sweeps_uses_local_chords_and_neighbor_pulse(self):
        _, _, _, snapshot, _ = adapted_fixture(count=5)
        plan = snapshot['plan']
        details = detail(range(1, 6))
        for i, bar in enumerate(plan['bars'], 1):
            bar.update(leader='strings_ensemble' if i == 3 else 'guitar', confirmed_strum=i != 3)
            details[i].update(ge2=2, chord_match=.8, guitar_slots=[0, 480, 960, 1440])
        decisions = guitar9.select_modes(assignments(plan['bars']), plan, details, [])
        self.assertEqual(decisions[3], ('transcribed_strum', 'continuous_chord_pulse'))
        details[3]['guitar_slots'] = [120, 600, 1080]
        self.assertEqual(guitar9.select_modes(assignments(plan['bars']), plan, details, [])[3][0], 'template')

    def test_recovery_only_in_locally_admitted_source_measures(self):
        c, p, g, snapshot, gate = adapted_fixture(count=1)
        plan = g['default_right_hand_plan']
        shared_plan = snapshot['plan']
        bar = shared_plan['bars'][0]
        event = dict(id='recovery_test', measure=1, start_tick=600, end_tick=720, pitch=52,
                     target_observation_refs=[], source_start_us=None)
        shared_plan['recovery_events'] = [event]
        plan['bar_assignments'] = assignments([bar])
        for leader in ('piano', 'strings_ensemble'):
            bar['leader'] = leader
            before = deepcopy(g)
            guitar9.bridge(p, gate, {})
            self.assertEqual(g['notes'], before['notes'])
            self.assertEqual(plan['bar_assignments'][0]['realization_kind'], 'template')
            actions, notes = guitar9._play(p, plan, [(0, BAR)], gate=gate)
            self.assertEqual((actions, notes), ([], []))
        bar.update(leader='guitar', style='picking',
                   guitar_backing=dict(non_pad_coverage=.7, cluster_count=5, beat_span=.75))
        actions, notes = guitar9._play(p, plan, [(0, BAR)], gate=gate)
        self.assertEqual([n['source_recovery_ref'] for n in notes], [event['id']])
        self.assertEqual(actions[0]['realization_kind'], 'source_picking')

    def test_plan_song_keeps_recovery_from_casting_a_mode_vote(self):
        from default_guitar_patterns import load_patterns

        _, project, _, snapshot, _ = adapted_fixture(count=1)
        bar = snapshot['plan']['bars'][0]
        snapshot['plan']['recovery_events'] = [dict(measure=1, id='copy')]
        library, digest = load_patterns()
        pattern = next(p.id for p in library.values() if p.meter == '4/4' and not p.strum)
        for leader in ('piano', 'strings_ensemble'):
            bar['leader'] = leader
            rows = assignments([bar])
            rows[0]['pattern_id'] = pattern
            prior = dict(bpm=100, bar_assignments=rows, continuity_evidence={})
            with (patch.object(guitar9.selection, 'plan_song', return_value=prior),
                  patch.object(guitar9, 'observe', return_value=detail([1]))):
                planned = guitar9.plan_song(project, rows, library, digest, {}, strum_evidence={})
            self.assertEqual(planned['bar_assignments'][0]['realization_kind'], 'template')



class GuitarComfort(TestCase):
    def test_empty_legato_map_still_filters_partial_and_keeps_acoustic_fields(self):
        clock = clock_at(.60, 1)
        raw = [observation(clock, 0, 0, 57, 290), observation(clock, 1, 120, 76, 180)]
        raw[1].update(views=['one'], band_db=-57., level_db=-30., contrast_db=2., rise_db=1.)
        plan = dict(bars=[dict(measure=1, start_tick=0, end_tick=BAR, picking_grid=120)],
                    guitar_onsets=[dict(observation_ref=r['id'], measure=1, pitch=r['pitch'], start_tick=r['start_tick'],
                                        end_tick=r['end_tick'], source_start_us=r['start_us']) for r in raw],
                    recovery_events=[], recovery_protection=[], replaced_noisy_ids=[], terminal_start_tick=BAR)
        snap = dict(version=9, plan=plan, observations=dict(events=raw, quiet_us=[]))
        got = list(guitar9._sources(snap, {}, guitar9._gate(dict(snap, plan=dict(plan, gate=[window(0,BAR,state='active')],
                   terminal_start_us=2_400_000))), clock, (), (), ()))
        self.assertEqual({k: got[1][k] for k in ('band_db', 'level_db', 'contrast_db', 'rise_db', 'views')},
                         {k: raw[1][k] for k in ('band_db', 'level_db', 'contrast_db', 'rise_db', 'views')})
        first, overtone = group(0, [57], length=300), group(120, [76], strong=False)
        first['rows'][0]['band_db'], overtone['rows'][0]['band_db'] = -35, -53
        v28 = guitar9.solve_phrase_v28([first, overtone], clock, legato_links={})
        self.assertEqual([g['tick'] for g, _, _ in v28], [0])
        slow_high = group(600, [73], strong=False)
        slow_high['rows'][0]['band_db'] = -56
        base = group(600, [61])
        base['rows'] += slow_high['rows']
        base['rows'][1]['id'] += 1
        self.assertEqual(len(solve_phrase_v27([base], clock, legato_links={})[0][1]), 2)
        self.assertEqual(len(guitar9.solve_phrase_v28([base], clock, legato_links={})[0][1]), 1)

    def test_hard_span_includes_ringing_frets_and_open_strings(self):
        clock = clock_at(.60, 1)
        fixed = [note('low', 4, 7, start=0, end=520, finger=1), note('mid', 3, 9, start=0, end=340, finger=2),
                 note('high', 2, 10, start=120, end=420, finger=3)]
        groups = [group(240, [76], length=240), group(600, [40], length=240)]
        paths = guitar9.solve_phrase_v28(groups, clock, fixed=fixed)
        notes = [*fixed, *(dict(id=f"{g['tick']}-{s}", start_tick=g['tick'], end_tick=r['end_tick'], string=s, fret=f)
                            for g, shape, _ in paths for (s, f), r in zip(shape, g['rows']))]
        ticks = sorted({n[k] for n in notes for k in ('start_tick', 'end_tick')})
        for t in ticks:
            active = [n for n in notes if n['start_tick'] <= t < n['end_tick']]
            self.assertEqual(len(active), len({n['string'] for n in active}))
            pressed = [n['fret'] for n in active if n['fret']]
            self.assertLessEqual(max(pressed, default=0) - min(pressed, default=0), 4)
        self.assertIn(0, [n['fret'] for n in notes if n['start_tick'] == 600])

    def test_independent_octave_survives_without_legato_exemption(self):
        clock = clock_at(.60, 1)
        a, b = group(0, [71], length=360), group(240, [61, 73])
        b['rows'][0].update(band_db=-32, tone_role='anchor_bass')
        b['rows'][1].update(band_db=-49, tone_role='technique')
        edge = (a['rows'][0]['id'], b['rows'][1]['id'])
        for links in ({}, {edge: dict(kind='hammer_on')}, {edge: dict(kind='pull_off')}):
            paths = guitar9.solve_phrase_v28([a, b], clock, legato_links=links)
            octave = [r for g, _, _ in paths for r in g['rows'] if r['id'] == edge[1]]
            self.assertTrue(octave)
            self.assertFalse(octave[0].get('requires_source_legato'))

    def test_short_fret_jump_and_actual_same_finger_are_bounded(self):
        c = clock_at(.70, 1)
        self.assertAlmostEqual(c.seconds(120) - c.seconds(0), .175)
        fixed = [note('start', 1, 5, start=0, end=119, finger=1)]
        target = group(120, [76])
        path = guitar9.solve_phrase_v28([group(0, [45]), target], c, fixed=fixed)
        self.assertNotIn((1, 12), [s for _, grip, _ in path for s in grip])
        self.assertFalse(guitar9._fret_jump_ok([5], [12], .175, 12))
        self.assertFalse(guitar9._fret_jump_ok([12], [2], .175, 12))
        self.assertIsNone(follow_fret_contacts(((1, (5, 0., True)),), [note('target', 1, 12, start=120)],
                                               (1,), 120, .175, 0, {'target'}, 12))
        self.assertIsNotNone(follow_fret_contacts(((1, (5, 0., True)),), [note('target', 1, 7, start=120)],
                                                    (1,), 120, .175, 0, {'target'}, 12))

    def test_sustained_high_foreground_can_leave_room_for_low_accompaniment(self):
        from instrumental_fingerstyle_v2 import plan_positions

        c = clock_at(.60, 2)
        top = observation(c, 500, 120, 74, 2150, 'synth_lead')
        source, snap, gate = foreground_fixture([top], [500], c)
        bound = shared.bind_foreground(snap, source.polyphonic_ir, gate, c)
        leads = []
        shared.guitar_foreground(leads, [], bound['plan']['foreground_phrases'], [], measured=True)
        protocol9.foreground_accompaniment(leads, bound, c)
        plan_positions(dict(configuration={}), c, [], leads, c.project['timing']['measure_timeline'])
        self.assertEqual(leads[0]['pitch_midi'], 62)
        self.assertLessEqual(leads[0]['fret'], 4)


class PianoAdaptation(TestCase):
    def test_rejects_tampered_attack_duration_for_piano_adaptation(self):
        clock, project, guitar, snapshot, gate = adapted_fixture(count=1)
        bar, = assignments(snapshot['plan']['bars'])
        bar.update(realization_kind='piano_to_guitar', pattern_id='PIANO_TO_GUITAR', picking_grid=120)
        plan = guitar['default_right_hand_plan']
        plan['bar_assignments'] = [bar]
        keys = protocol9.piano_keys(snapshot, clock, gate)
        _, notes = guitar9._play(project, plan, [], gate=gate, piano=[(1, 0, BAR)], keys=keys)
        self.assertTrue(notes)
        guitar['notes'] = notes
        guitar9.rebuild_picking_actions(guitar)
        solve_default_fingers(guitar, clock.project)
        guitar9.verify_picking(guitar, snapshot, gate, clock)

        attack = guitar['attack_events'][0]
        attack['right_hand_duration_ticks'] += 120
        with self.assertRaisesRegex(ValueError, '钢琴移植动作与拨弦音符不符'):
            guitar9.verify_picking(guitar, snapshot, gate, clock)

    def test_render_only_edits_ranges_and_binds_original_keys(self):
        c, p, g, snapshot, gate = adapted_fixture(intro=BAR + 480)
        rows = assignments(snapshot['plan']['bars'][1:], {2:[[BAR+480, 2*BAR]], 4:[[3*BAR, 3*BAR+753]]})
        for b in rows:
            b.update(realization_kind='piano_to_guitar', pattern_id='PIANO_TO_GUITAR', picking_grid=120)
        fixed = [note('intro', 5, 3, start=BAR+240, end=BAR+450, finger=2),
                 note('outro', 6, 3, start=3*BAR+753, end=4*BAR, finger=2)]
        plan = g['default_right_hand_plan']
        plan['bar_assignments'] = rows
        piano_spans = [(b['measure'], a, z) for b in rows for a, z in b['ranges']]
        keys = protocol9.piano_keys(snapshot, c, gate)
        actions, notes = guitar9._play(p, plan, [], gate=gate, fixed=fixed, piano=piano_spans, keys=keys)
        self.assertGreaterEqual(len(actions), 10)
        for x in notes + actions:
            number = x.get('picking_measure', x.get('measure'))
            end = x.get('end_tick', x['start_tick'] + x.get('action_span_ticks', 0))
            self.assertTrue(any(m == number and a <= x['start_tick'] < end <= z for m, a, z in piano_spans))
        self.assertTrue(all(n['fret'] <= 4 for n in notes))
        self.assertEqual(max(len(a['strings']) for a in actions), 2)
        self.assertTrue({BAR+480, 2*BAR, 3*BAR} <= {a['start_tick'] for a in actions})
        g.update(notes=notes + deepcopy(fixed), default_pattern_actions=actions, attack_events=[])
        guitar9.rebuild_picking_actions(g)
        solve_default_fingers(g, c.project)
        self.assertEqual([n for n in g['notes'] if n['id'] in ('intro', 'outro')], fixed)
        self.assertTrue(validate_finger_continuity(g, c.project)['valid'])
        guitar9.verify_picking(g, snapshot, gate, c)
        moved = deepcopy(g)
        candidate = next(n for n in moved['notes'] if guitar9.is_piano_adaptation(n))
        candidate['start_tick'] += 120
        candidate['end_tick'] += 120
        guitar9.rebuild_picking_actions(moved)
        with self.assertRaisesRegex(ValueError, '钢琴移植音的观测'):
            guitar9.verify_picking(moved, snapshot, gate, c)
        refolded = deepcopy(g)
        candidate = next(n for n in refolded['notes'] if guitar9.is_piano_adaptation(n))
        candidate['source_octave_shift'] += 12
        with self.assertRaisesRegex(ValueError, '钢琴移植音的观测'):
            guitar9.verify_picking(refolded, snapshot, gate, c)

    def test_piano_ignores_adapted_actions_even_if_they_have_a_projection_label(self):
        c, _, g, snapshot, gate = adapted_fixture(count=2)
        actions = [dict(id='adapted', start_tick=0, action_span_ticks=240, pattern_id='PIANO_TO_GUITAR',
                        realization_kind='piano_to_guitar', projection_kind='right_hand_picking')]
        g['default_pattern_actions'] = actions
        self.assertEqual(guitar_source_actions(g, precise=True), [])
        self.assertIsNone(_channel(dict(leader='guitar', routes={'piano': {'mode':'synthesis'}}),
                                   actions, protocol=9, tick=60))
        source, form = piano_fixture(c, snapshot['observations']['events'], actions=actions, gate=gate)
        source.accompaniment_v38 = snapshot
        snapshot['plan']['foreground_phrases'] = []
        notes, _ = material(source, form)
        self.assertTrue(notes)
        self.assertTrue(all(n['origin'] == 'piano_original' and n['source_id'].startswith('observation/')
                            and verify_source_note(source, n) for n in notes))

    def test_default_and_explicit_pipeline_replay_and_print_identically(self):
        from accompaniment_export import write_midi
        from collections import defaultdict
        from default_guitar_song_plan_v27 import _spacing_form
        from instrumental_finalization_v2 import require_project_policy
        from piano_v2_arrange import arrange_piano_v2
        from piano_v2_source import _source
        from piano_v2_stage import _pack_source, unpack
        from printing.performance import html_document
        from publish_new_song import Stage, build_release, save
        from returned_catalogue import V3_SUFFIXES, file_digest
        from score_audio_delivery import delivery_parts
        from score_follow_sources import _release

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, SMG_YOURMT3_CACHE_DIR=str(root), SMG_YOURMT3_EXPECTED='',
                                     SMG_YOURMT3_POLICY='required'))
        os.environ.pop('SMG_ACCOMPANIMENT_POLICY_VERSION', None)
        os.environ.pop('SMG_VOICE_POLICY_VERSION', None)
        with patch.object(pipeline, 'cache_fixture', side_effect=piano_cache):
            project, _ = pipeline.generate(root, version='3.12', intro=True)
            default_project, _ = pipeline.generate(root, version=None, intro=True)
        self.assertEqual(default_project, project)
        guitar = project['arrangements']['guitar']
        require_project_policy(project, '3.12')
        replayed, result = pipeline.replay(project)
        self.assertTrue(result['instrumental_arrangement_replayed'])
        self.assertEqual(replayed['arrangements']['guitar']['notes'], guitar['notes'])
        self.assertEqual(guitar['instrumental_voice_replay']['performance_protocol']['version'], 9)
        piano_actions = [e for e in guitar['default_pattern_actions'] if guitar9.is_piano_adaptation(e)]
        self.assertTrue(piano_actions)
        track, voice, bars = delivery_parts(project)
        cols = [defaultdict(list) for _ in bars]
        for n in guitar['notes']:
            i = next(i for i, b in enumerate(bars) if b['start_tick'] <= n['start_tick'] < b['end_tick'])
            cols[i][n['start_tick']].append(n)
        html, rows, *_ = html_document(project, _spacing_form(project, bars, cols), bars, 210, '')
        self.assertTrue(rows)
        self.assertIn('data-tab=', html)
        self.assertIsNone(guitar9.verify_comfort(guitar, SongClock(voice)))
        midi = root / 'guitar.mid'
        write_midi(midi, track, voice)
        hashes = {k: sha256(k.encode()).hexdigest() for k in (*V3_SUFFIXES, '.musicxml', '.mxl')}
        hashes['guitar_midi'] = file_digest(midi)
        tracks = {k: dict(name=k + '.mp3', sha256=hashes['original_audio' if k == 'mix_audio' else k])
                  for k in ('mix_audio', 'guitar_audio', 'vocals_audio', 'accompaniment_audio')}
        for dirname in ('score', 'prepared'):
            (root / dirname / 'guitar').mkdir(parents=True)
            save(root / dirname / 'project.json', project)
            save(root / dirname / 'guitar/repeat_plan.json', dict(actual_measure_timeline=bars))
        save(root / 'prepared/verification.json', dict(passed=True, pages=1, paper_width_mm=210,
             layout_rows=[dict(source_measures=list(range(1, len(bars) + 1)))]))
        save(root / 'prepared/实印边界.json', dict(passed=True))
        binding = dict(mode='single', full_recording=True, recording_rests=[], frames=352800, tracks=tracks,
                       source_sha256=file_digest(root / 'score/project.json'),
                       prepared_sha256=file_digest(root / 'prepared/project.json'),
                       route_sha256=file_digest(root / 'prepared/guitar/repeat_plan.json'),
                       pdf_sha256=hashes['guitar_pdf'], midi_sha256=hashes['guitar_midi'])
        source = _source('synthetic', deepcopy(project), bars, binding, midi.read_bytes())
        self.assertEqual(source.binding['performance_protocol'], 9)
        self.assertFalse(any(guitar9.is_piano_adaptation(e) for e in source.guitar_actions_v38))
        arranged = arrange_piano_v2(source).to_dict()
        packet = root / 'piano.json.gz'
        digest = sha256(json.dumps(arranged, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()
        packet.write_bytes(_pack_source(source, arranged, tracks, digest))
        reopened, _ = unpack(packet, original=project)
        self.assertEqual(reopened.binding['performance_protocol'], 9)
        self.assertTrue(validate_effective_bindings(guitar)['valid'])
        target = root / 'task/release_v33'
        target.parent.mkdir()
        edition = Stage(source.song, root, root / 'score', target, dict(guitar=dict(pages=1)), {}, project, {})
        build_release(edition, root, hashes, target)
        self.assertEqual(_release(root, source.song, {k: dict(sha256=hashes[k]) for k in V3_SUFFIXES}), (target, binding))


class ForegroundAudit(TestCase):
    def test_seven_semitone_line_is_eligible(self):
        c = clock_at(.60, 2)
        upper = [observation(c, 500, 240, 69, 720, 'wind_brass'),
                 observation(c, 501, 960, 76, 600, 'wind_brass')]
        s, snap, gate = foreground_fixture(upper, [500, 501], c)
        line, = shared.bind_foreground(snap, s.polyphonic_ir, gate, c)['plan']['foreground_phrases']
        self.assertEqual([n['pitch_midi'] for n in line['events']], [69, 76])
        self.assertEqual(line['steps'], 1)

    def test_short_pad_is_recorded_but_same_slot_numbered_lead_is_not_rejected(self):
        c = clock_at(.60, 2)
        pad = observation(c, 900, 240, 73, 120, 'strings_ensemble')
        source, snap, gate = foreground_fixture([pad], [], c)
        short = dict(event_id='short', pitch_midi=73, family='strings_ensemble', verified_attack=True,
                     start_seconds=c.seconds(240), end_seconds=c.seconds(360))
        source.polyphonic_ir['lead_voice'] = [short]
        plan = shared.bind_foreground(snap, source.polyphonic_ir, gate, c)['plan']
        rejects = {r['source_ref']: r['reason'] for r in plan['foreground_rejections']}
        self.assertEqual(rejects['observation/900'], 'short_pad')
        self.assertEqual(rejects['lead_voice/short'], 'short_pad')
        self.assertTrue(protocol9.rejected_foreground(short, gate))
        self.assertFalse(protocol9.rejected_foreground(dict(short, event_id='other'), gate))
        self.assertTrue(protocol9.rejected_foreground(dict(short, source_ref='observation/900'), gate))

    def test_harmonic_foundation_needs_audible_evidence(self):
        c = clock_at(.60, 2)
        pad = observation(c, 900, 0, 73, 2520, 'strings_ensemble')
        silent = observation(c, 901, 0, 61, 2520)
        silent['band_db'] = -114.
        source, snap, gate = foreground_fixture([pad, silent], [900, 901], c, contour_data(c, 73))
        result = shared.bind_foreground(snap, source.polyphonic_ir, gate, c)['plan']
        self.assertEqual(result['foreground_phrases'][0]['events'][0]['source_ref'], 'observation/900')

    def test_foreground_ir_binding_rejects_unknown_ref_and_double_disposition(self):
        c = clock_at(.60, 2)
        pad = observation(c, 900, 240, 73, 120, 'strings_ensemble')
        src, snap, gate = foreground_fixture([pad], [], c)
        src.polyphonic_ir['inner_voices'] = [dict(event_id='pad', pitch_midi=73, family='strings_ensemble',
                                                  start_seconds=c.seconds(240), end_seconds=c.seconds(360))]
        plan = shared.bind_foreground(snap, src.polyphonic_ir, gate, c)['plan']
        protocol9.validate_foreground_sources(plan, snap['observations'], src.polyphonic_ir)
        for case in ('unknown_ir', 'observation_pitch', 'same_reference'):
            suspect = deepcopy(plan)
            if case == 'unknown_ir':
                suspect['foreground_rejections'][-1]['source_ref'] = 'inner_voices/absent'
            elif case == 'observation_pitch':
                suspect['foreground_rejections'][0]['pitch_midi'] += 1
            else:
                suspect['foreground_rejections'].append(dict(suspect['foreground_rejections'][0]))
            with self.subTest(case=case), self.assertRaises(ValueError):
                protocol9.validate_foreground_sources(suspect, snap['observations'], src.polyphonic_ir)


class FretHistoryAudit(TestCase):
    def test_last_release_is_used_instead_of_previous_attack(self):
        first = note('held', 2, 1, start=0, end=960, finger=1)
        remembered = follow_fret_contacts((), [first], (1,), 0, 0., 0, {'held'}, 12, end_second=1.)
        second = note('late', 2, 9, start=961, end=1080, finger=1)
        self.assertIsNone(follow_fret_contacts(remembered, [second], (1,), 961, 1.001, 0,
                                              {'late'}, 12, end_second=1.2))
        self.assertIsNotNone(follow_fret_contacts(remembered, [second], (2,), 961, 1.001, 0,
                                                 {'late'}, 12, end_second=1.2))

    def test_fixed_note_touching_either_end_is_checked_during_search(self):
        clock = clock_at(.60, 1)
        for t, fixed_a, fixed_z in ((120, 0, 120), (0, 120, 240)):
            with self.subTest(t=t):
                g = group(t, [71], length=120)
                fixed = [note('fixed', 1, 1, start=fixed_a, end=fixed_z, finger=1)]
                def variants(given, rows, *_):
                    yield given, ((1, 7),), 0.
                    yield dict(given, rows=[]), (), 10.
                with patch.object(guitar9, '_variants', variants):
                    chosen = guitar9._best_path([g], {t: g['rows']}, clock, {}, fixed, {}, ())
                self.assertEqual(chosen, [])

    def test_capo_change_rechecks_the_finger_on_a_sustained_open_string(self):
        c = clock_at(.60, 1)
        _, _, g, _, _ = adapted_fixture(count=1)
        g['configuration'].update(capo_fret=2, capo_segments=[dict(start_tick=240, capo_fret=0)])
        held = note('held', 2, 0, start=0, end=480, finger=0, source_picking_ref=1)
        held['pitch_midi'] += 2
        g['notes'] = [held]
        report = validate_finger_continuity(g, c.project)
        self.assertFalse(report['valid'])
        self.assertIn('240', report['errors'][0])
        with self.assertRaises(ValueError):
            guitar9.verify_comfort(g, c)

    def test_piano_upper_voice_must_stay_above_an_active_bass(self):
        clock = clock_at(.60, 1)
        g = group(120, [45])
        g.update(realization_kind='piano_to_guitar')
        g['rows'][0]['tone_role'] = 'contour'
        kept = [note('bass', 4, 2, start=0, end=360, role='bass', arrangement_role='anchor_bass', finger=2)]
        paths = guitar9.solve_phrase_v28([g], clock, fixed=kept)
        self.assertTrue(all(r['pitch'] >= kept[0]['pitch_midi'] and fret <= 4
                            for group_, hands, _ in paths for r, (_, fret) in zip(group_['rows'], hands)))
        low_contour = dict(note('contour', 5, 0, start=120, end=240, finger=0),
                           arrangement_origin='piano_to_guitar', arrangement_role='contour')
        with self.assertRaisesRegex(ValueError, '高声部低于'):
            guitar9.verify_comfort(dict(notes=kept + [low_contour]), clock)


class SectionAudit(TestCase):
    def test_isolated_dense_picking_smooths_only_inside_a_connected_phrase(self):
        c, _, _, snap, _ = adapted_fixture(count=3)
        plan = snap['plan']
        bs = plan['bars']
        bs[1].update(leader='guitar', style='picking',
                     guitar_backing=dict(non_pad_coverage=.68, cluster_count=11, beat_span=1., ge2_clusters=6))
        for b in (bs[0], bs[2]):
            b['leader'] = 'piano'
            b['routes']['piano']['coverage'] = .7
        stats = detail((1, 2, 3))
        for r in stats.values():
            r.update(guitar_slots=[0, 240, 480, 840, 1200], slots=[0, 480, 960, 1440])
        layout = assignments(bs)
        self.assertEqual(guitar9.select_modes(layout, plan, stats, [])[2][0], 'template')
        for rules in (dict(capo_edges=[BAR]), dict(protection=[(BAR-30, BAR+30)])):
            self.assertEqual(guitar9.select_modes(layout, plan, stats, [], **rules)[2][0], 'source_picking')
        broken = dict(plan, effective_sections=[window(BAR-30, BAR+30, c, kind='interlude')])
        self.assertEqual(guitar9.select_modes(layout, broken, stats, [])[2][0], 'source_picking')

    def test_piano_pulse_votes_restart_on_meter_capo_and_protected_boundaries(self):
        c, _, g, snap, gate = adapted_fixture(count=3)
        snap['plan']['bars'][1]['meter'] = [6, 8]
        g['configuration']['capo_segments'] = [dict(start_tick=2*BAR, capo_fret=1)]
        keys = protocol9.piano_keys(snap, c, gate)
        cuts = [(600, 720)]
        windows = [(i+1, i*BAR, (i+1)*BAR) for i in range(3)]
        strikes = guitar9._piano_strikes(g, snap['plan'], c, gate, windows, keys, protection=cuts)
        self.assertTrue(strikes)
        runs = {next(v[1] for t, v in strikes.items() if a <= t < b)
                for a,b in ((0,600),(720,BAR),(BAR,2*BAR),(2*BAR,3*BAR))}
        self.assertEqual(len(runs), 4)

    def test_ordinary_piano_windows_are_planned_even_without_strum_reference_rows(self):
        from default_guitar_patterns import load_patterns

        _, project, _, snap, _ = adapted_fixture(count=2)
        library, digest = load_patterns()
        layout = assignments(snap['plan']['bars'])
        calls = []
        def safe_windows(**kwargs):
            calls.append(kwargs)
            return layout
        initial = dict(bpm=100, bar_assignments=[], continuity_evidence={})
        with (patch.object(guitar9.selection, 'plan_song', return_value=initial),
              patch.object(guitar9, 'observe', return_value=detail([1, 2]))):
            plan = guitar9.plan_song(project, [], library, digest, {}, strum_evidence={}, split_windows=safe_windows)
        self.assertEqual(calls, [dict(preserve=set())])
        self.assertEqual([r['realization_kind'] for r in plan['bar_assignments']], ['piano_to_guitar'] * 2)


def piano_cache(root):
    from polyphonic_ir_v3 import VIEWS, SCHEMA_VERSION, cache_key, cache_policy

    c = SongClock(fixture(4)['accepted_vocal_project'])
    rows = piano_observations(c)
    wave = root / 'other.wav'
    sf.write(wave, sound(c, rows), RATE)
    vocals = root / 'vocals.wav'
    sf.write(vocals, np.zeros(round(c.seconds(c.total_ticks) * RATE)), RATE)
    digest = sha256(wave.read_bytes()).hexdigest()
    binding = cache_policy(digest, digest)
    key = cache_key(binding)
    events = [dict(start=r['start_us']/US, end=r['end_us']/US, pitch=r['pitch'], family='piano', program=0)
              for r in rows]
    packet = dict(binding=binding, key=key, schema_version=SCHEMA_VERSION, duration_seconds=c.seconds(c.total_ticks),
                  sample_rate=RATE, channels=1, tracks={v:events for v in VIEWS})
    cache = root / f'ymt3_v1_{key}.json.gz'
    cache.write_bytes(gzip.compress(json.dumps(packet).encode(), mtime=0))
    sources = {k:dict(path=str(wave), sha256=digest, offset_seconds=0.) for k in ('other', 'accompaniment')}
    sources['vocals'] = dict(path=str(vocals), sha256=sha256(vocals.read_bytes()).hexdigest(), offset_seconds=0.)
    return sources, cache
