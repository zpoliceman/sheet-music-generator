"""Wave 1 acceptance with synthetic audio and offline protocol 8 replay."""
from contextlib import ExitStack
from copy import deepcopy
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import json

import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
import accompaniment_observations_v311 as features
from accompaniment_observations_v38 import US, bindings, sealed
import accompaniment_plan_v38 as dispatch
import accompaniment_plan_v39 as precise
import accompaniment_plan_v311 as v311
import accompaniment_policy as policy
from guitar_articulation_evidence import classify_probe
from guitar_phrase_correspondence import Harmony
from harmony_v2_guitar import _digest
from polyphonic_ir_v3 import VIEWS
from test_accompaniment_v39 import attack, window
from test_accompaniment_v310 import clock_at
from test_harmony_v2_round3 import fixture

RATE = 12000
BAR = 1920
PHRASE = (
    ((0, 44, 190), (240, 51, 145), (480, 58, 112), (600, 60, 190), (960, 46, 170),
     (1200, 53, 175), (1440, 55, 111), (1560, 53, 175), (1800, 58, 105)),
    ((0, 48, 195), (240, 55, 170), (480, 60, 115), (600, 63, 155), (960, 43, 180),
     (1200, 50, 165), (1440, 55, 160), (1680, 59, 185)),
)


def observation(clock, ident, a, pitch, length, family='guitar', **extra):
    r = attack(clock, ident, a, pitch, family, views=tuple(VIEWS), rise_db=8.)
    end = round(clock.seconds(a + length) * US)
    r.update(end_tick=a + length, end_us=end, **extra)
    r['candidates'] = [[v, r['start_us'], end, family, 25] for v in r['views']]
    return r


def relabel(row, family):
    return dict(row, family=family, candidates=[[*c[:3], family, c[4]] for c in row['candidates']])


def probe(a, b, *, glide=.06, ratio=.28, drop=5.):
    return dict(from_id=a['id'], to_id=b['id'], from_pitch=a['pitch'], to_pitch=b['pitch'],
                delta_pitch=b['pitch'] - a['pitch'], gap_us=b['start_us'] - a['end_us'],
                ioi_us=b['start_us'] - a['start_us'], predecessor_drop_db=drop, glide_score=glide,
                pluck_transient_ratio=ratio, target_band_db=-38., target_contrast_db=6., target_rise_db=2.)


def sound(clock, score):
    audio = np.zeros(round(clock.seconds(clock.total_ticks) * RATE), dtype=np.float32)
    for row in score:
        a, z = [round(row[k] * RATE / US) for k in ('start_us', 'end_us')]
        z = min(z, len(audio))
        t = np.arange(z - a) / RATE
        if not len(t):
            continue
        f = 440 * 2 ** ((row['pitch'] - 69) / 12)
        attack_gain = np.minimum(1., t / .004)
        release_gain = np.minimum(1., (t[-1] - t) / .012)
        envelope = .16 * row.get('test_gain', 1.) * attack_gain * release_gain * np.exp(-t / .22)
        audio[a:z] += envelope * (np.sin(2 * np.pi * f * t) + .32 * np.sin(4 * np.pi * f * t)
                                  + .13 * np.sin(6 * np.pi * f * t))
    return audio


def repeated(count=2):
    clock = clock_at(.60, 2 * count)
    shared = dict(sections=[], harmony_windows=[], phrase_harmony_plan=dict(phrases=[]))
    rows = []
    for i in range(2 * count):
        first = i * BAR
        roots = (8, 10) if i % 2 == 0 else (0, 7)
        for half, root in enumerate(roots):
            a = first + half * BAR // 2
            quality = ('', 'sus2', 'maj7', '')[i // 2 % 4] if i % 2 == 0 else ('m' if half == 0 else '')
            chord = dict(root_pc=root, bass_pc=root, quality=quality, pitch_classes=[root, (root + 7) % 12])
            shared['harmony_windows'].append(window(a, a + BAR // 2, selected=chord))
        for relative, pitch, length in PHRASE[i % 2]:
            rows.append(observation(clock, len(rows), first + relative, pitch, length))
    return clock, shared, rows


def extract(clock, shared, rows, truth, pair_probes=()):
    audio = sound(clock, truth)
    record = dict(events=rows, quiet_us=[])
    packet = features.extract_acoustic_v311(clock.project, shared, record, audio={'other': (audio, RATE)},
                                            pair_probes=pair_probes)
    return dict(record, acoustic_v311=packet)


def run(clock, shared, rows, truth, pair_probes=()):
    record = extract(clock, shared, rows, truth, pair_probes)
    return v311.build(clock.project, shared, record, dict(peaks=[]))


class IndependentAttacks(TestCase):
    def test_same_pitch_light_restrike_survives_both_instruments_but_decay_is_suppressed(self):
        c = clock_at(.60, 1)
        t = np.arange(round(c.seconds(c.total_ticks) * RATE)) / RATE
        tone = np.sin(2*np.pi * (440 * 2**((55-69)/12)) * t)
        held = .20 * np.exp(-t/.19) * tone
        renewed = held + np.where(t >= .075, .13 * np.exp(-(t-.075)/.19) * tone, 0.)
        for family, waveform, expected in (('guitar', renewed, [0, 1]), ('piano', renewed, [0, 1]),
                                           ('guitar', held, [0])):
            with self.subTest(family=family, expected=expected):
                rows = [observation(c, 0, 0, 55, 420, family), observation(c, 1, 60, 55, 360, family)]
                rows[1]['rise_db'] = -2.6
                record = dict(events=rows, quiet_us=[])
                bits = features.extract_acoustic_v311(c.project, {}, record, audio={'other': (waveform, RATE)})
                plan = v311.build(c.project, {}, dict(record, acoustic_v311=bits), dict(peaks=[]))
                self.assertEqual(plan['attacks'], expected)
                short, = bits['same_pitch_restarts']
                self.assertEqual(short['start_us'], 75_000)
                self.assertEqual(short['decaying'], len(expected) == 1)
                self.assertEqual([r['id'] for r in plan['suppressed_ghosts']], [1] if len(expected) == 1 else [])
                v311.validate_plan(plan, record, bits, c.project)

    def test_confirmed_guitar_alternate_keeps_its_own_observation_id(self):
        c = clock_at(.60, 1)
        held = observation(c, 0, 0, 55, 240)
        ghost = observation(c, 1, 254, 55, 375, 'piano')
        ghost['rise_db'] = -1.4
        ghost['candidates'][0][1] = round(c.seconds(246) * US)
        ghost['candidates'][0][3] = 'guitar'
        fresh = observation(c, 2, 265, 55, 130)
        fresh.update(rise_db=-.01, views=fresh['views'][:2], candidates=fresh['candidates'][:2])
        next_attack = observation(c, 3, 480, 50, 175)
        record = dict(events=[held, ghost, fresh, next_attack], quiet_us=[])
        bits = features.extract_acoustic_v311(c.project, {}, record, audio={})
        peak = dict(time_us=fresh['start_us'], drum_ratio=.1, prominence=2., reexcitation=.86, strength=2.)
        plan = v311.build(c.project, {}, dict(record, acoustic_v311=bits), dict(peaks=[peak]))
        self.assertIn((1, 'guitar'), [(r['id'], r['family']) for r in plan['suppressed_ghosts']])
        self.assertEqual(plan['guitar_attacks'], [0, 2, 3])
        self.assertEqual(plan['attacks'], [0, 1, 3])
        resolved = {r['id']: r for r in plan['resolved_events']}
        self.assertEqual(resolved[2]['alternate_of'], 1)
        self.assertEqual(resolved[1]['family'], 'piano')
        v311.validate_plan(plan, record, bits, c.project)

    def test_same_pitch_ghost_and_weak_pull_off(self):
        c = clock_at(.60, 1)
        a = observation(c, 0, 0, 55, 110)
        ghost = observation(c, 1, 132, 55, 145)
        ghost['rise_db'] = -5.
        b = observation(c, 2, 120, 53, 175)
        b['rise_db'] = -3.3
        piano = observation(c, 3, 0, 48, 220, 'piano')
        piano_ghost = observation(c, 4, 240, 48, 180, 'piano')
        piano_ghost['rise_db'] = -5.
        later = observation(c, 5, 360, 50, 180)
        plan = run(c, {}, [a, ghost, b, piano, piano_ghost, later], [a, b, piano, later], [probe(a, b)])
        self.assertEqual({(r['id'], r['held_ref'], r['family']) for r in plan['suppressed_ghosts']},
                         {(1, 0, 'guitar')})
        self.assertEqual(plan['guitar_attacks'], [0, 5])
        rescued, = plan['recovery_events']
        self.assertEqual((rescued['origin'], rescued['target_observation_refs'], rescued['technique_candidate']),
                         ('weak_guitar_rescue', [2], 'pull_off'))
        edge, = plan['legato_candidates']
        self.assertEqual((edge['from_ref'], edge['to_ref'], edge['from_pitch'], edge['to_pitch']), (0, rescued['id'], 55, 53))

        peak = dict(time_us=ghost['start_us'], drum_ratio=.1, prominence=2., reexcitation=.86, strength=2.)
        record = extract(c, {}, [a, ghost, b, later], [a, b, later], [probe(a, b)])
        restarted = v311.build(c.project, {}, record, dict(peaks=[peak]))
        self.assertFalse(restarted['suppressed_ghosts'])
        self.assertIn(1, restarted['guitar_attacks'])

    def test_early_bass_alignment_stops_at_rest_gate(self):
        c = clock_at(1.44, 2)
        bars = c.project['timing']['measure_timeline']
        music = dict(harmony_windows=[window(0, BAR, selected=dict(root_pc=2, bass_pc=2)),
                                      window(BAR, 2 * BAR, selected=dict(root_pc=0, bass_pc=7))])
        harmony = Harmony(music)
        us = round(c.seconds(BAR) * US) - 15_000
        self.assertAlmostEqual(c.tick(us / US), BAR - 5.)
        self.assertEqual(v311.aligned_bar_slot(bars, [0, BAR], c, us, 60, harmony.pitches, pitch=43), (1, BAR))
        self.assertEqual(v311.aligned_bar_slot(bars, [0, BAR], c, us, 60, harmony.pitches, pitch=46), (0, BAR - 60))
        rows = [observation(c, i, tick, pitch, 160) for i, (tick, pitch) in enumerate(
                ((1680, 50), (1915, 43), (2160, 55), (2400, 60)))]
        record = dict(events=rows, quiet_us=[])
        base = v311.build(c.project, music, record, dict(peaks=[]))
        aligned, = base['bar_alignments']
        self.assertEqual((aligned['measure'], aligned['start_tick'], aligned['source_start_us']),
                         (bars[1]['number'], BAR, us))
        raw = dict(rest_intervals=[window(BAR - 15, BAR, c)],
                   allowed_onset_intervals=[window(0, 2 * BAR, c)], texture_onset_intervals=[window(0, 2 * BAR, c)])
        section = dict(start_tick=BAR, end_tick=2 * BAR, section_id='next', kind='interlude')
        gate = dispatch.combine(raw, dict(version=8, plan=base, observations=record), c, dict(sections=[section]))
        self.assertNotIn(1, gate['section_activity_v38']['next']['attacks'])
        open_gate = dispatch.combine(dict(raw, rest_intervals=[]), dict(version=8, plan=base, observations=record),
                                     c, dict(sections=[section]))
        self.assertIn(1, open_gate['section_activity_v38']['next']['attacks'])

    def test_rounded_barline_belongs_to_the_new_measure(self):
        c = clock_at(1.2, 14)
        bars = c.project['timing']['measure_timeline']
        starts = [b['start_tick'] for b in bars]
        edge = 24960
        us = round(c.seconds(edge)*US)
        self.assertLess(c.tick(us/US), edge)
        self.assertAlmostEqual(c.tick(us/US), edge)
        for delta, index, slot in ((-1, 12, edge-120), (0, 13, edge), (1, 13, edge)):
            with self.subTest(microseconds=delta):
                self.assertEqual(v311.aligned_bar_slot(bars, starts, c, us+delta, 120, lambda _:()),
                                 (index, slot))
        rows = [observation(c, i, tick, 55+2*i, 155)
                for i, tick in enumerate((edge-240, edge, edge+240))]
        record = dict(events=rows, quiet_us=[])
        packet = features.extract_acoustic_v311(c.project, {}, record, pair_probes=[])
        plan = v311.build(c.project, {}, dict(record, acoustic_v311=packet), dict(peaks=[]))
        onset = next(r for r in plan['guitar_onsets'] if r['observation_ref'] == 1)
        self.assertEqual((onset['measure'], onset['start_tick']), (14, edge))
        self.assertFalse(any(r['observation_ref'] == 1 for r in plan['bar_alignments']))
        v311.validate_plan(plan, record, packet, c.project)


class MaskingExperiment(TestCase):
    def test_cross_bar_independent_onset_is_linked_without_recovery(self):
        from accompaniment_phrase_recovery import recover

        c = clock_at(.60, 2)
        bars = c.project['timing']['measure_timeline']
        donor = dict(observation(c, 0, 0, 55, 150), measure=1, slot_tick=0, length_tick=150)
        kept = dict(observation(c, 1, BAR-10, 55, 150), measure=2, slot_tick=BAR, length_tick=150)
        raw = dict(kept, measure=1, slot_tick=BAR-120)
        pair = dict(target_measure=2, target_start_tick=BAR,target_end_tick=2*BAR,
                    donor_start_tick=0,donor_observation_refs=[0],evidence=dict(method='acoustic_cqt'))
        matches = [dict(id='match_0', transpose=0, pairs=[pair])]
        unit = dict(start_tick=BAR,end_tick=2*BAR,pad_share=.7,strings_share=.7,leader='strings_ensemble',
                    masking_ratio=.65,vocal_mask=0.)
        outcomes = recover(matches,bars,[donor,kept],[donor,raw],{2:np.full(features.SHAPE,-38)},[unit],
                           [window(0,2*BAR,state='active')],[],c,[],10*US,Harmony({}),lambda _:False)
        self.assertEqual(outcomes, ([], [], [], [], {('match_0', 0): 1}))

    def test_real_deleted_audio_is_quiet_and_active_strings_still_mask(self):
        from guitar_phrase_correspondence import contour_support

        c, shared, truth = repeated()
        start = 2 * BAR + 1560
        target = next(r for r in truth if r['start_tick'] == start)
        remaining = [r for r in truth if r is not target]
        matrix = np.full(features.SHAPE, -96, dtype=np.int8)
        matrix[target['pitch']-features.LOW_MIDI, 12] = -40
        bars = c.project['timing']['measure_timeline']
        self.assertFalse(contour_support(matrix, bars[2], start, target['pitch']))
        clean = run(c, shared, remaining, remaining)
        self.assertFalse([r for r in clean['recovery_events'] if r['start_tick'] == start])
        padding = [observation(c, 100+i, start, p, 145, 'strings_ensemble') for i,p in enumerate((49,61,70))]
        masked = run(c, shared, remaining+padding, remaining+padding)
        self.assertFalse([r for r in masked['recovery_events'] if r['start_tick'] == start])
        masked = run(c, shared, remaining+padding, remaining+padding+[dict(target, test_gain=.35)])
        recovered = [r for r in masked['recovery_events'] if r['start_tick'] == start]
        self.assertEqual([(r['origin'], r['pitch']) for r in recovered], [('phrase_copy', target['pitch'])])

    def assert_recovered(self, result, missing, origin, observed, donor_source):
        recovered = [r for r in result['recovery_events'] if r['origin'] == origin]
        self.assertEqual({(r['start_tick'], r['pitch']) for r in recovered},
                         {(r['start_tick'], r['pitch']) for r in missing})
        self.assertEqual(len(recovered), len(missing))
        source = {r['id']: r for r in donor_source}
        original = {(r['start_tick'], r['pitch']): r for r in missing}
        for r in recovered:
            witness, = r['donor_observation_refs']
            self.assertIn(witness, result['guitar_attacks'])
            self.assertEqual(source[witness]['pitch'], r['pitch'])
            self.assertEqual(r['end_tick'], original[r['start_tick'], r['pitch']]['end_tick'])
            self.assertEqual(r['target_observation_refs'], [original[r['start_tick'], r['pitch']]['id']] if observed else [])
            self.assertTrue(r['phrase_match_id'])
        self.assertEqual(set(result['repeated_support']), {r['id'] for r in missing} if observed else set())
        return len(recovered)

    def test_single_multiple_and_half_bar_observation_removal(self):
        report = []
        for count, offsets, label in ((2, (1560,), 'single'), (4, (480, 600, 960), 'consecutive'),
                                       (2, (0, 240, 480, 600), 'empty-half')):
            with self.subTest(repetitions=count, label=label):
                c, shared, truth = repeated(count)
                target = 2 * BAR
                missing = [r for r in truth if r['start_tick'] - target in offsets]
                rows = [r for r in truth if r not in missing]
                p = [probe(truth[2], truth[3]), probe(truth[6], truth[7])]
                result = run(c, shared, rows, truth, p)
                restored = self.assert_recovered(result, missing, 'phrase_copy', False, rows)
                report.append(f'{label}={restored}/{len(missing)}')
                self.assertEqual(result['phrase_matches'][0]['granularity'], 'phrase')
                if label == 'empty-half':
                    strike = next(r for r in result['recovery_events'] if r['start_tick'] == target + 600)
                    self.assertEqual(strike['technique_candidate'], 'hammer_on')
                if label == 'single':
                    pull, = result['recovery_events']
                    self.assertEqual(pull['technique_candidate'], 'pull_off')
        print('Wave 1 masking: ' + ', '.join(report), flush=True)

    def test_louder_separated_vocals_leave_a_clear_donor_for_string_masking(self):
        c, shared, truth = repeated()
        shared['arranged_harmony'] = [
            dict(start_tick=h['start_tick'], end_tick=h['end_tick'], **h['selected'])
            for h in shared['harmony_windows']
        ]
        for h in shared['harmony_windows'][4:6]:
            h['selected'] = dict(h['selected'], root_pc=1, bass_pc=1)
        start = 2 * BAR + 1560
        missing = next(r for r in truth if r['start_tick'] == start)
        padding = [observation(c, 100+i, start+offset, p, 145, 'strings_ensemble')
                   for i, (offset, p) in enumerate(((0, 49), (0, 61), (0, 70), (-120, 56), (-120, 63)))]
        rows = [r for r in truth if r is not missing] + padding
        other = sound(c, rows+[dict(missing, test_gain=.35)])
        audio = {'other': (other, RATE), 'accompaniment': (other, RATE),
                 'vocals': (other * 10**(8/20), RATE), 'drums': (np.zeros_like(other), RATE)}
        record = dict(events=rows, quiet_us=[])
        packet = features.extract_acoustic_v311(c.project, shared, record, audio=audio, pair_probes=[])
        plan = v311.build(c.project, shared, dict(record, acoustic_v311=packet), dict(peaks=[]))
        features.validate_acoustic_v311(packet, record, plan['clock_digest'], range(1, 5))
        donor = next(r for r in plan['unit_clarity'] if r['measure'] == 1 and r['grain'] == 'bar')
        target = next(r for r in plan['unit_clarity'] if r['measure'] == 3 and r['grain'] == 'bar')
        donor_levels = packet['bar_metrics'][0]
        self.assertAlmostEqual(donor_levels['vocal_rms_db'] - donor_levels['other_rms_db'], 8., places=1)
        self.assertAlmostEqual(donor_levels['masking_ratio'], .3354, places=3)
        self.assertTrue(donor['clear'], donor)
        self.assertFalse(target['clear'], target)
        self.assertGreaterEqual(target['strings_share'], .35)
        self.assertEqual(target['harmony'][0]['root_pc'], donor['harmony'][0]['root_pc'])
        restored, = [r for r in plan['recovery_events'] if r['start_tick'] == start]
        self.assertEqual((restored['origin'], restored['pitch']), ('phrase_copy', missing['pitch']))
        self.assertIn(restored['donor_observation_refs'][0], {r['id'] for r in truth if r['start_tick'] < BAR})
        v311.validate_plan(plan, record, packet, c.project)

    def test_reattribution_and_preserved_variation(self):
        c, shared, truth = repeated()
        start = 2 * BAR
        bar_rows = [r for r in truth if start <= r['start_tick'] < start + BAR]
        aliases = [relabel(r, 'piano' if r is bar_rows[-1] else 'strings_ensemble')
                   for i, r in enumerate(bar_rows) if i not in (0, 1, 7)]
        padding = [observation(c, 100 + i, start + i * 120, 81 + i, 150, 'strings_ensemble') for i in range(2)]
        rows = [r for r in truth if r['id'] not in {n['id'] for n in aliases}] + aliases + padding
        result = run(c, shared, rows, truth)
        self.assertEqual(result['bars'][2]['guitar_backing']['pad_share'], .65)
        restored = self.assert_recovered(result, aliases, 'reattributed_obs', True, truth)
        self.assertFalse(any(r['origin'] == 'phrase_copy' for r in result['recovery_events']))

        expected = bar_rows[3]
        alternate = observation(c, expected['id'], expected['start_tick'], 62, 190)
        unchanged = [r for r in rows if r['id'] != expected['id']] + [alternate]
        modified_audio = [r if r is not expected else alternate for r in truth]
        record = extract(c, shared, unchanged, modified_audio)
        varied = v311.build(c.project, shared, record, dict(peaks=[]))
        self.assertIn(alternate['id'], varied['guitar_attacks'])
        self.assertEqual([r['observation_ref'] for r in varied['preserved_variations']], [alternate['id']])
        self.assertFalse(any(r['start_tick'] == alternate['start_tick'] for r in varied['recovery_events']))
        self.assertNotIn(alternate['id'], varied['replaced_noisy_ids'])
        v311.validate_plan(varied, record, record['acoustic_v311'], c.project)
        print(f'Wave 1 ownership: reattributed={restored}/{len(aliases)}, preserved_variations=1/1, pad_share=0.65', flush=True)

    def test_protected_rest_ringout_exit_and_strum_reject_copy(self):
        c, shared, truth = repeated()
        start = 2 * BAR
        stop = start + BAR
        rows = [r for r in truth if not start <= r['start_tick'] < start + BAR // 2]
        for key, reason in (('rest_intervals', 'ambient_rest'), ('ringout_intervals', 'ringout'),
                            ('guitar_exit_intervals', 'guitar_exit'), ('protected_intervals', 'protected'),
                            ('confirmed_strum_intervals', 'confirmed_strum'), ('', 'low_other_energy')):
            with self.subTest(reason=reason):
                music = dict(shared, **{key: [[start, stop]]}) if key else shared
                audio = truth if key else [r for r in truth if not start <= r['start_tick'] < stop]
                result = run(c, music, rows, audio)
                self.assertFalse([r for r in result['recovery_events'] if start <= r['start_tick'] < stop])
                self.assertTrue(any(r['start_tick'] == start and r['rejected_reason'] == reason
                                    for r in result['recovery_rejections']))
        print('Wave 1 protected ranges: false copies=0 across 6 cases', flush=True)

    def test_conflicting_clear_peers_do_not_supply_copy(self):
        c, shared, truth = repeated(4)
        a, b = 2 * BAR + 600, 4 * BAR + 600
        replacement = next(r for r in truth if r['start_tick'] == a)
        alternate = observation(c, replacement['id'], a, 62, 190)
        rows = [r if r is not replacement else alternate for r in truth]
        result = run(c, shared, [r for r in rows if r['start_tick'] != b], rows)
        self.assertTrue(any(r['rejected_reason'] == 'conflicting_clear_peers' and r['start_tick'] == 4 * BAR
                            for r in result['recovery_rejections']))
        self.assertFalse(any(r['start_tick'] == b for r in result['recovery_events']))
        print('Wave 1 conflicting clear peers: false copies=0 across 1 case', flush=True)

    def test_disputed_half_bar_blocks_that_tick_in_the_full_bar_copy(self):
        c, shared, truth = repeated(3)
        target = 4*BAR+600
        sounding = [dict(r, pitch=r['pitch']+(3 if 2*BAR+960 <= r['start_tick'] < 3*BAR else 0))
                    for r in truth]
        rows = [dict(r, pitch=r['pitch']+(2 if r['start_tick'] == 2*BAR+600 else 0))
                for r in sounding if r['start_tick'] != target]
        record = extract(c, shared, rows, sounding)
        packet = record['acoustic_v311']
        plan = v311.build(c.project, shared, record, dict(peaks=[]))
        match, = [m for m in plan['phrase_matches'] if any(p['target_measure'] == 5 for p in m['pairs'])]
        pair, = [p for p in match['pairs'] if p['target_measure'] == 5]
        self.assertEqual((pair['target_start_tick'], pair['target_end_tick']), (4*BAR, 5*BAR))
        dispute, = [r for r in plan['recovery_rejections'] if target in r.get('disputed_ticks', ())]
        self.assertEqual((dispute['start_tick'], dispute['end_tick']), (4*BAR, 4*BAR+960))
        self.assertFalse(any(r['start_tick'] == target for r in plan['recovery_events']))
        v311.validate_plan(plan, record, packet, c.project)

        from accompaniment_phrase_recovery import recovered_event
        donor = next(r for r in rows if r['start_tick'] == 600)
        event = recovered_event(c.project['timing']['measure_timeline'][4], target, target+190,
                                donor['pitch'], 'phrase_copy', dict(donor, measure=1), None, match['id'], 'masked')
        forged = dict(plan, recovery_events=[*plan['recovery_events'], event])
        with self.assertRaisesRegex(ValueError, 'recovery_events.disputed_ticks'):
            v311.validate_plan(forged, record, packet, c.project)
        forged['recovery_rejections'] = [r for r in plan['recovery_rejections'] if r is not dispute]
        with self.assertRaisesRegex(ValueError, 'phrase_matches.disputed_ticks'):
            v311.validate_plan(forged, record, packet, c.project)

    def test_weak_observation_and_isolated_noise_have_distinct_provenance(self):
        c, shared, truth = repeated()
        start = 2 * BAR
        weak = next(r for r in truth if r['start_tick'] == start + 480)
        absent = next(r for r in truth if r['start_tick'] == start + 600)
        noise = observation(c, 100, absent['start_tick'], 71, 95)
        noise.update(rise_db=.3, views=[noise['views'][0]], candidates=noise['candidates'][:1])
        rows = [r for r in truth if r is not weak and r is not absent]
        rows = [relabel(r, 'strings_ensemble') if start <= r['start_tick'] < start + BAR and r['pitch'] != 44
                else r for r in rows]
        rows.extend((dict(weak, rise_db=-1.), noise))
        result = run(c, shared, rows, truth)
        by_slot = {r['start_tick']: r for r in result['recovery_events']}
        self.assertEqual((by_slot[weak['start_tick']]['origin'], by_slot[weak['start_tick']]['target_observation_refs']),
                         ('weak_guitar_rescue', [weak['id']]))
        self.assertEqual((by_slot[absent['start_tick']]['origin'], by_slot[absent['start_tick']]['pitch']),
                         ('phrase_copy', absent['pitch']))
        self.assertNotIn(noise['id'], result['guitar_attacks'])
        self.assertEqual(result['replaced_noisy_ids'], [])

    def test_unaccepted_guitar_noise_does_not_block_copy_or_reattribution(self):
        c, shared, truth = repeated()
        t = 2 * BAR + 600
        missing = next(r for r in truth if r['start_tick'] == t)
        for pitch, alias in ((71, None), (missing['pitch'], None), (71, 'strings_ensemble')):
            with self.subTest(pitch=pitch, alias=alias):
                noise = observation(c, 101, t, pitch, 95)
                noise.update(rise_db=-3., contrast_db=.7, band_db=-91.,
                             views=noise['views'][:1], candidates=noise['candidates'][:1])
                rows = [r for r in truth if r is not missing] + [noise]
                if alias:
                    rows.append(relabel(missing, alias))
                result = run(c, shared, rows, truth)
                copied = next(r for r in result['recovery_events'] if r['start_tick'] == t)
                self.assertEqual(copied['origin'], 'reattributed_obs' if alias else 'phrase_copy')
                self.assertNotIn(noise['id'], result['replaced_noisy_ids'])


class AcousticAndMatching(TestCase):
    def test_reverse_drift_polyphony_and_noise_keep_glide_score_in_range(self):
        ridge = np.zeros((4,7))
        ridge[np.arange(4), [5,4,3,2]] = 1.
        self.assertEqual(features._glide(type('Spectrum',(),{'bands':lambda *_:ridge})(),0,55,57),0.)
        c = clock_at(.60, 1)
        rows = [observation(c,0,96,55,110), observation(c,1,192,57,160), observation(c,2,180,59,160)]
        t = np.arange(round(c.seconds(c.total_ticks)*RATE))/RATE
        f = 440 * 2**((57-69)/12) * 2**(-np.clip((t-.15)/.17,0,1)/6)
        audio = .08*np.sin(2*np.pi*np.cumsum(f)/RATE) + sound(c,rows) + .002*np.random.default_rng(8).normal(size=len(t))
        record = dict(events=rows,quiet_us=[])
        bits = features.extract_acoustic_v311(c.project,{},record,audio={'other':(audio,RATE)})
        self.assertTrue(bits['pair_probes'])
        self.assertTrue(all(0. <= p['glide_score'] <= 1. for p in bits['pair_probes']))
        features.validate_acoustic_v311(bits,record,_digest(c.project['timing']),[1])

    def test_natural_picking_dynamics_supply_only_unmasked_donor(self):
        from guitar_phrase_correspondence import _clarity

        guitar = [dict(slot_tick=i * 160, start_us=i * 200_000, pitch=51 + i % 7, id=i,
                       family='guitar', views=tuple(VIEWS), rise_db=8. if i in (0, 3, 6, 8, 10) else 2. + i % 4,
                       contrast_db=6.) for i in range(12)]
        route = dict(leader='guitar', guitar_backing=dict(pad_share=.04))
        clear = _clarity(guitar, guitar, route, dict(masking_ratio=.10), 0, BAR, 480)
        self.assertEqual((clear['onsets'], clear['clear_onsets']), (12, 5))
        self.assertTrue(clear['clear'])
        self.assertTrue(_clarity(guitar, guitar, route, dict(masking_ratio=.52), 0, BAR, 480)['clear'])
        self.assertFalse(_clarity(guitar, guitar, route, dict(masking_ratio=.65), 0, BAR, 480)['clear'])
        route['guitar_backing']['pad_share'] = .32
        self.assertFalse(_clarity(guitar, guitar, route, {}, 0, BAR, 480)['clear'])

    def test_dense_fingerpicking_matches_the_chorus_within_the_same_chord(self):
        from accompaniment_phrase_recovery import recover
        from guitar_phrase_correspondence import _clarity, find_matches

        c = clock_at(.60, 4)
        bars = c.project['timing']['measure_timeline']
        harmony = Harmony(dict(harmony=[window(0, 4*BAR, root_pc=8, bass_pc=8)]))
        local = []
        for i, upper in enumerate((65, 62, 69, 62)):
            pattern = [(t, upper if t % 480 else 48 + (t // 480) % 2 * 3)
                       for t in range(0, BAR, 120) if i != 3 or t in (0, 960)]
            phrase = []
            for j, (tick, pitch) in enumerate(pattern):
                n = observation(c, 100*i+j, i*BAR+tick, pitch, 110)
                n.update(slot_tick=n['start_tick'], measure=i+1, length_tick=110, contrast_db=7.,
                         views=n['views'][:2 if j % 2 else 4], rise_db=8. if j % 4 != 0 else 5.)
                phrase.append(n)
            local.append(phrase)

        routes = [dict(leader='guitar', guitar_backing=dict(pad_share=.08)) for _ in bars]
        routes[-1] = dict(leader='strings_ensemble', guitar_backing=dict(pad_share=.35))
        levels = [dict(masking_ratio=.22, other_rms_db=-24.) for _ in bars]
        levels[-1] = dict(masking_ratio=.62, other_rms_db=-24.)
        metrics = {i+1: dict(level, halves=[level, level]) for i, level in enumerate(levels)}
        contours = {}
        for i, texture_bin in enumerate((11, 12, 13, 12), 1):
            matrix = np.full((features.HIGH_MIDI-features.LOW_MIDI+1, features.SLICES), -100, dtype=np.int8)
            matrix[[6, 8, 10, texture_bin], :] = -32
            if i == 4:
                matrix[18, :] = -43
                matrix[62-features.LOW_MIDI, 5] = -49
            contours[i] = matrix
        strings = [observation(c, 400+i, 3*BAR+i*120, 76, 110, 'strings_ensemble',
                               slot_tick=3*BAR+i*120, measure=4, length_tick=110) for i in range(6)]
        windows = [window(0, 4*BAR, state='active')]
        matches, details, rejected = find_matches(bars, routes, [], local, [*local[:3], local[3]+strings],
                                                  harmony, contours, metrics, windows, [], c)
        full = {r['measure']: r for r in details if r['grain'] == 'bar'}
        self.assertTrue(all(full[i]['clear'] for i in (1, 2, 3)))
        self.assertEqual((full[2]['onsets'], full[2]['clear_onsets'], full[2]['multi_view_share']), (16, 4, .5))
        self.assertFalse(full[4]['clear'])
        for mask in (dict(masking_ratio=.65), dict(masking_ratio=.22)):
            share = .35 if mask['masking_ratio'] < .65 else .0
            self.assertFalse(_clarity(local[1], local[1], routes[1], mask, BAR, 2*BAR, 480,
                                      strings_share=share)['clear'])
        self.assertFalse(_clarity(local[1], local[1], routes[1], levels[1], BAR, 2*BAR, 480, legacy=True)['clear'])
        pair, = [p for m in matches if not m['transpose'] for p in m['pairs'] if p['target_measure'] == 4]
        self.assertEqual((pair['donor_measure'], pair['target_start_tick'], pair['target_end_tick']), (2, 3*BAR, 4*BAR))
        self.assertGreater(pair['evidence']['cosine'], .94)
        self.assertFalse(any(r['measure'] == 4 and r['rejected_reason'] == 'conflicting_clear_peers' for r in rejected))
        notes = [n for phrase in local for n in phrase]
        events, *_ = recover(matches, bars, notes, notes, contours, details, windows, [], c, [],
                             round(c.seconds(4*BAR)*US), harmony, lambda _: False)
        recovered = [e for e in events if e['measure'] == 4]
        self.assertTrue(recovered)
        self.assertEqual({e['donor_measure'] for e in recovered}, {2})
        self.assertIn((3*BAR+600, 62), {(e['start_tick'], e['pitch']) for e in recovered})

    def test_variations_ignore_the_strength_of_a_note_already_present(self):
        from types import SimpleNamespace
        from guitar_phrase_correspondence import _variation

        def unit(pattern):
            return SimpleNamespace(start=0, guitar=[dict(slot_tick=t, pitch=p, views=VIEWS, rise_db=rise,
                                                        contrast_db=7.) for t, p, rise in pattern])

        left = unit(((0, 55, 8.), (0, 59, 3.), (120, 57, 8.), (360, 55, 3.)))
        right = unit(((0, 55, 3.), (0, 59, 8.), (120, 57, 3.), (360, 55, 8.)))
        self.assertFalse(_variation(left, right))
        self.assertTrue(_variation(left, unit(((0, 62, 8.), (120, 57, 8.)))))
        shifted = unit(((240, 55, 8.), (480, 57, 8.)))
        self.assertTrue(_variation(left, shifted))

    def test_dense_double_stops_do_not_open_the_fingerpicking_exception(self):
        from guitar_phrase_correspondence import _clarity

        c = clock_at(.60, 1)
        notes = [dict(observation(c, j*2+i, j*120, p, 105),
                      measure=1, slot_tick=j*120, views=VIEWS[:4 if (i+j) % 2 else 2],
                      rise_db=8. if j % 2 else 5., contrast_db=7.)
                 for j in range(16) for i, p in enumerate((48, 60))]
        metrics = dict(masking_ratio=.1)
        for style in ('strum', 'picking'):
            route = dict(leader='guitar', style=style, guitar_backing=dict(pad_share=.08))
            self.assertFalse(_clarity(notes, notes, route, metrics, 0, BAR, 480)['clear'])

    def test_top_acoustic_band_keeps_the_inclusive_85_basis_point_edge(self):
        from types import SimpleNamespace
        from guitar_phrase_correspondence import _competing_pairs

        a, b, c, target = (SimpleNamespace(guitar=[], start=0, clarity=dict(clear=True)) for _ in range(4))
        pairs = [(donor, target, dict(method='acoustic_cqt', cosine=cosine, low_cosine=.95))
                 for donor, cosine in ((a, 1.), (b, .9150), (c, .9149))]
        self.assertEqual(_competing_pairs(target, pairs), pairs[:2])

    def test_slide_hammer_pull_and_pluck_probe_classes(self):
        c = clock_at(.60, 1)
        a = observation(c, 0, 240, 58, 115)
        b = observation(c, 1, 360, 60, 150)
        self.assertEqual(classify_probe(probe(a, b, glide=.73))[0], 'slide')
        self.assertEqual(classify_probe(probe(a, b))[0], 'hammer_on')
        self.assertEqual(classify_probe(probe(dict(a, pitch=55), dict(b, pitch=53)))[0], 'pull_off')
        self.assertEqual(classify_probe(probe(a, b, ratio=1.18))[0], 'pluck')

    def test_polyphonic_resonance_relaxes_contrast_only_for_pass1_targets(self):
        for left, right, glide, contrast, kind in ((55, 53, .06, -.5, 'pull_off'), (60, 58, .94, -1.1, 'slide')):
            with self.subTest(kind=kind):
                c = clock_at(.90, 3)
                a = observation(c, 0, 420, left, 112)
                b = observation(c, 1, 540, right, 112)
                evidence = dict(probe(a, b, glide=glide, ratio=.01, drop=18.5),
                                target_contrast_db=contrast, target_rise_db=11.1)
                rows = [a, b, observation(c, 2, 480, 46, 160),
                        observation(c, 3, 900, 51, 110), observation(c, 4, 1140, 57, 110)]
                self.assertIsNone(classify_probe(evidence))
                self.assertEqual(classify_probe(evidence, confirmed_target=True)[0], kind)
                for key, value in (('target_rise_db', 5.99), ('predecessor_drop_db', 5.99),
                                   ('target_band_db', -86), ('target_contrast_db', -2.01)):
                    self.assertIsNone(classify_probe(dict(evidence, **{key: value}), confirmed_target=True))
                record = extract(c, {}, rows, rows, [evidence])
                plan = v311.build(c.project, {}, record, dict(peaks=[]))
                event, = plan['legato_candidates']
                self.assertEqual((event['from_ref'], event['to_ref'], event['kind']), (a['id'], b['id'], kind))
                self.assertIn(b['id'], plan['guitar_attacks'])
                v311.validate_plan(plan, record, record['acoustic_v311'], c.project)

                weak = dict(b, views=['basic_pitch'], candidates=[['basic_pitch', b['start_us'], b['end_us'],
                                                                 'guitar', 25]], rise_db=0., contrast_db=0.)
                record = extract(c, {}, [a, weak, *rows[2:]], rows, [evidence])
                plan = v311.build(c.project, {}, record, dict(peaks=[]))
                self.assertNotIn(weak['id'], plan['guitar_attacks'])
                self.assertEqual(plan['legato_candidates'], [])
                self.assertFalse(any(weak['id'] in r['target_observation_refs'] for r in plan['recovery_events']))

    def test_polyphonic_energy_transfer_recovers_supported_weak_targets(self):
        from guitar_articulation_evidence import direct_connections

        examples = ((.72, 55, 53, .06, 18.5, 11.1, .005, -35.1, -.52, 2.39, 4, 7, 'pull_off'),
                    (1.084, 60, 58, .943, 20.8, 10.4, 0., -42.5, -1.07, .39, 2, 13, 'slide'))
        for beat, left, right, glide, drop, rise, ratio, band, contrast, local, views, overhang, kind in examples:
            with self.subTest(kind=kind):
                c = clock_at(beat, 3)
                a = observation(c, 37, 360, left, 120+overhang)
                b = observation(c, 38, 480, right, 112)
                b.update(rise_db=-1., band_db=band, contrast_db=local, views=b['views'][:views],
                         candidates=b['candidates'][:views])
                p = dict(probe(a, b, glide=glide, ratio=ratio, drop=drop),
                         target_band_db=band, target_contrast_db=contrast, target_rise_db=rise)
                rows = [observation(c, 1, 0, 46, 160), a, b, observation(c, 2, 960, 51, 110)]
                record = extract(c, {}, rows, rows, [p])
                plan = v311.build(c.project, {}, record, dict(peaks=[]))
                self.assertNotIn(b['id'], plan['guitar_attacks'])
                event, = plan['recovery_events']
                self.assertEqual((event['target_observation_refs'], event['technique_candidate']), ([b['id']], kind))
                edge, = plan['legato_candidates']
                self.assertEqual((edge['from_ref'], edge['to_ref'], edge['kind']), (a['id'], event['id'], kind))
                v311.validate_plan(plan, record, record['acoustic_v311'], c.project)

                a, b = (dict(n, measure=1, slot_tick=n['start_tick']) for n in (a, b))
                def links(target, evidence, **options):
                    return list(direct_connections([a], [target], [evidence], lambda _: False,
                                                   lambda *_: False, **options))
                self.assertFalse(links(b, p, legacy=True))
                for changes in (dict(views=b['views'][:1]), dict(band_db=-56.01), dict(contrast_db=-.01)):
                    with self.subTest(observation=changes):
                        self.assertFalse(links(dict(b, **changes), p))
                for key, invalid in (('predecessor_drop_db', 9.99), ('target_rise_db', 7.99),
                                     ('target_band_db', -50.01), ('target_contrast_db', -1.51),
                                     ('pluck_transient_ratio', .151), ('gap_us', -45_001)):
                    with self.subTest(probe=key):
                        self.assertFalse(links(b, dict(p, **{key: invalid})))

    def test_adjacent_note_leakage_cannot_rescue_a_phantom_legato(self):
        from guitar_articulation_evidence import connection_kind, weak_pitch_peak

        c = clock_at(.72, 3)
        a = observation(c, 37, 360, 46, 120)
        ghost = observation(c, 38, 480, 43, 112)
        ghost.update(rise_db=-1., band_db=-35., contrast_db=1.09)
        actual = observation(c, 42, 480, 44, 192)
        outer = [observation(c, 1, 0, 55, 140), observation(c, 2, 960, 51, 120)]
        record = extract(c, {}, [*outer, a, ghost], [*outer, dict(a, test_gain=1.8), actual], None)
        packet = record['acoustic_v311']
        evidence, = packet['pair_probes']
        self.assertGreaterEqual(evidence['predecessor_drop_db'], 10.)
        self.assertGreaterEqual(evidence['target_rise_db'], 8.)
        self.assertLessEqual(evidence['pluck_transient_ratio'], .15)
        self.assertGreaterEqual(evidence['target_contrast_db'], -1.5)
        a, ghost = (dict(n, slot_tick=n['start_tick']) for n in (a, ghost))
        peak = weak_pitch_peak(features.bar_contours(packet)[1], c.project['timing']['measure_timeline'][0], ghost)
        self.assertFalse(peak)
        self.assertEqual(connection_kind(evidence, a, ghost, confirmed=False, spectral_peak=True)[0], 'slide')
        self.assertIsNone(connection_kind(evidence, a, ghost, confirmed=False, spectral_peak=peak))
        self.assertIsNone(connection_kind(evidence, a, ghost, confirmed=False))
        result = v311.build(c.project, {}, record, dict(peaks=[]))
        self.assertNotIn(38, result['guitar_attacks'])
        self.assertFalse(result['recovery_events'])
        self.assertFalse(result['legato_candidates'])

    def test_same_onset_double_stop_is_one_anchor(self):
        c, shared, truth = repeated()
        # Two matching pitches at the same attack supply only one anchor.
        left = [truth[0], observation(c, 100, 0, 51, 190), truth[2], truth[3]]
        right = [observation(c, 101, 2 * BAR, 44, 190), observation(c, 102, 2 * BAR + 9, 51, 190)]
        record = dict(events=left + right + [truth[-1]])
        result = v311.build(c.project, shared, record, dict(peaks=[]))
        self.assertFalse(result['phrase_matches'])
        self.assertFalse(result['recovery_events'])
        right[1] = observation(c, 102, 2 * BAR + 480, 58, 112)
        result = v311.build(c.project, shared, dict(events=left + right + [truth[-1]]), dict(peaks=[]))
        self.assertTrue(any(p['evidence']['method'] == 'independent_onsets'
                            for m in result['phrase_matches'] for p in m['pairs']))

    def test_roots_basses_and_same_harmony_color(self):
        c, shared, truth = repeated()
        edited = deepcopy(shared)
        edited['harmony_windows'][4]['selected'].update(root_pc=0, bass_pc=0, quality='m')
        edited['harmony_windows'][5]['selected']['bass_pc'] = 5
        rows = [r for r in truth if r['start_tick'] != 2 * BAR + 600]
        changed = run(c, edited, rows, truth)
        self.assertFalse(any(r['measure'] == 3 for r in changed['recovery_events']))
        compatible = run(c, shared, rows, truth)
        self.assertEqual(len(compatible['recovery_events']), 1)

    def test_signal_extractor_measures_contour_and_pitch_transition(self):
        c = clock_at(.60, 1)
        a = observation(c, 0, 120, 55, 112)
        b = observation(c, 1, 240, 53, 170)
        audio = sound(c, [a, b])
        record = dict(events=[a, b])
        packet = features.extract_acoustic_v311(c.project, {}, record, audio={'other': (audio, RATE)})
        measure = c.project['timing']['measure_timeline'][0]['number']
        features.validate_acoustic_v311(packet, record, _digest(c.project['timing']), [measure])
        self.assertEqual(packet, features.extract_acoustic_v311(c.project, {}, record, audio={'other': (audio, RATE)}))
        matrix = features.bar_contours(packet)[measure]
        self.assertEqual(matrix.shape, (37, 16))
        self.assertEqual(int(matrix[:, 1].argmax()) + features.LOW_MIDI, 55)
        measured, = packet['pair_probes']
        self.assertGreater(measured['predecessor_drop_db'], 2.)
        self.assertGreater(measured['target_rise_db'], 3.)
        self.assertLess(measured['glide_score'], .48)
        metrics, = packet['bar_metrics']
        self.assertIsNone(metrics['acc_rms_db'])
        self.assertEqual(metrics['halves'][1]['other_rms_db'], -96)

    def test_extractor_distinguishes_a_continuous_glide_from_a_pitch_step(self):
        c = clock_at(.60, 1)
        a = observation(c, 0, 120, 55, 112)
        b = observation(c, 1, 240, 58, 170)
        time = np.arange(round(c.seconds(c.total_ticks) * RATE)) / RATE
        onset = b['start_us'] / US
        scores = []
        for span in (0., .070):
            fraction = np.clip((time - (onset - .57 * span)) / max(1e-8, span), 0, 1)
            phase = np.cumsum(2 * np.pi * (440 * 2 ** ((55 + 3 * fraction - 69) / 12)) / RATE)
            signal = .18 * (np.sin(phase) + .30 * np.sin(2 * phase) + .12 * np.sin(3 * phase))
            audio = signal * (time > .14) * (time < .54)
            bits = features.extract_acoustic_v311(c.project, {}, dict(events=[a, b]), audio={'other': (audio, RATE)})
            measured, = bits['pair_probes']
            scores.append(measured['glide_score'])
        self.assertLess(scores[0], .48)
        self.assertGreaterEqual(scores[1], .48)

    def test_equal_transposition_across_two_bars_is_diagnostic_only(self):
        c, shared, truth = repeated()
        for w in shared['harmony_windows'][4:]:
            for k in ('root_pc', 'bass_pc'):
                w['selected'][k] = (w['selected'][k] + 2) % 12
            w['selected']['pitch_classes'] = [(p + 2) % 12 for p in w['selected']['pitch_classes']]
        truth = [dict(r, pitch=r['pitch'] + 2) if r['start_tick'] >= 2 * BAR else r for r in truth]
        rows = [r for r in truth if r['start_tick'] != 2 * BAR + 600]
        result = run(c, shared, rows, truth)
        relation = next(r for r in result['phrase_matches'] if r['pairs'][0]['target_measure'] == 3)
        self.assertEqual((relation['relation_kind'], relation['transpose'], len(relation['pairs'])),
                         ('transposed_phrase', 2, 2))
        self.assertFalse(result['recovery_events'])

    def test_a_match_cannot_be_inherited_through_another_bar(self):
        c = clock_at(.60, 3)
        shared = dict(harmony=[window(0, 3 * BAR, root_pc=0, bass_pc=0)])
        patterns = (((0, 48), (240, 55), (480, 64), (720, 60), (960, 48)),
                    ((0, 48), (240, 55), (480, 67), (720, 62), (960, 50)),
                    ((480, 67), (720, 62)))
        rows = []
        for i, pattern in enumerate(patterns):
            for tick, pitch in pattern:
                n = observation(c, len(rows), i * BAR + tick, pitch, 190)
                if i in (1, 2):
                    n.update(rise_db=3.0, views=n['views'][:2], candidates=n['candidates'][:2])
                rows.append(n)
        result = v311.build(c.project, shared, dict(events=rows), dict(peaks=[]))
        self.assertTrue(any(pair['donor_measure'] == 1 and pair['target_measure'] == 2
                            for match in result['phrase_matches'] for pair in match['pairs']))
        self.assertFalse(any(pair['donor_measure'] == 1 and pair['target_measure'] == 3
                             for match in result['phrase_matches'] for pair in match['pairs']))
        self.assertFalse(any(r['donor_measure'] == 1 and r['measure'] == 3 for r in result['recovery_events']))
        clear_b = [observation(c, r['id'], r['start_tick'], r['pitch'], 190)
                   for r in rows if BAR <= r['start_tick'] < 2 * BAR]
        result = v311.build(c.project, shared, dict(events=clear_b + rows[-2:]), dict(peaks=[]))
        self.assertTrue(any(pair['donor_measure'] == 2 and pair['target_measure'] == 3
                            for m in result['phrase_matches'] for pair in m['pairs']))

    def test_large_contour_obeys_storage_budget(self):
        c = clock_at(.53, 240)
        rng = np.random.default_rng(172)
        rows = [observation(c, i, tick, int(rng.integers(40, 77)), int(rng.integers(100, 360)))
                for i, tick in enumerate(range(0, c.total_ticks, 120))]
        bits = features.extract_acoustic_v311(c.project, {}, dict(events=rows), audio={'other': (sound(c, rows), RATE)},
                                             pair_probes=[])
        self.assertEqual(bits['bar_cqt_status'], 'measured')
        self.assertLess(len(bits['bar_cqt_db']), 100_000)
        self.assertEqual(len(features.bar_contours(bits)), 240)
        print(f'Wave 1 contour: 240 bars, {len(rows)} notes, {len(bits["bar_cqt_db"])} bytes', flush=True)


class ProtocolEight(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def _inputs(self, *, vocal_gain=0.):
        c, shared, truth = repeated()
        project = fixture(4)
        project['accepted_vocal_project'] = deepcopy(c.project)
        project['accepted_vocal_project'].pop('vocal_cleanup_v38')
        project['shared_analysis'] = shared
        audio = sound(c, truth)
        binding = dict(sources={})
        for name, samples in (('other', audio), ('accompaniment', audio), ('vocals', audio * vocal_gain),
                              ('drums', np.zeros_like(audio))):
            path = self.root / (name + '.wav')
            sf.write(path, samples, RATE, subtype='FLOAT')
            with path.open('rb') as f:
                sha = file_digest(f, 'sha256').hexdigest()
            binding['sources'][name] = dict(path=path.name, sha256=sha, offset_seconds=0.)
        shared['input_binding'] = binding
        full = dict(coverage=dict(start_us=0, end_us=round(c.seconds(c.total_ticks) * US)), cache_key='fixture',
                    cache_sha256='a' * 64, input_binding_digest=_digest(binding), peaks=[])
        data = [r for r in truth if r['start_tick'] not in (2 * BAR + 600, 2 * BAR + 1560)]
        obs = sealed(version='four-view-1', events=data, views=list(VIEWS), view_coverage={}, quiet_us=[],
                     source_bindings=bindings(shared), **{k: v for k, v in full.items() if k != 'peaks'})
        return project, c, full, obs

    def test_legacy_masking_snapshot_replays_and_recalibrates_offline(self):
        work, c, full, obs = self._inputs(vocal_gain=10**(8/20))
        legacy = features.extract_acoustic_v311(c.project, work['shared_analysis'], obs, self.root)
        for bar in legacy['bar_metrics']:
            for level in (bar, *bar['halves']):
                vocal_ratio = 10**((level['vocal_rms_db'] - level['other_rms_db']) / 10)
                level['masking_ratio'] = round(vocal_ratio / (1 + vocal_ratio), 4)
        legacy['version'] = features.LEGACY_FEATURE_VERSION
        legacy = sealed(**{k: v for k, v in legacy.items() if k != 'digest'})
        original = deepcopy(work)
        with patch('strum_transcription_evidence.capture_acoustic_v311', return_value=legacy):
            dispatch.prepare(original, full, [obs], None, self.root, protocol=8)
        saved = dispatch.bind_foreground(original[dispatch.KEY], dict(sections=[]), {}, c)
        self.assertFalse(any(unit['clear'] for unit in saved['plan']['unit_clarity']))
        raw = json.dumps(saved)

        strict = deepcopy(work)
        updated = deepcopy(work)
        with patch('strum_transcription_evidence.capture_acoustic_v311', side_effect=AssertionError):
            dispatch.prepare(strict, full, [], {dispatch.KEY: saved}, self.root, protocol=8)
            dispatch.prepare(updated, full, [], None, self.root, protocol=8, source_snapshot=saved)
        self.assertEqual(dispatch.bind_foreground(strict[dispatch.KEY], dict(sections=[]), {}, c, saved), saved)
        recalibrated = dispatch.bind_foreground(updated[dispatch.KEY], dict(sections=[]), {}, c)
        dispatch.validate_snapshot(recalibrated, updated['accepted_vocal_project'], protocol=8)
        self.assertEqual(recalibrated['acoustic_v311']['version'], features.FEATURE_VERSION)
        self.assertTrue(any(unit['clear'] for unit in recalibrated['plan']['unit_clarity']))
        self.assertEqual(json.dumps(saved), raw)

    def test_rebar_reprojects_timed_cqt_or_omits_legacy_cqt_and_rejects_strict_mismatch(self):
        work, c, full, obs = self._inputs()
        first = deepcopy(work)
        dispatch.prepare(first,full,[obs],None,self.root,protocol=8)
        snap = dispatch.bind_foreground(first[dispatch.KEY],dict(sections=[]),{},c)
        shifted = deepcopy(work)
        bars = shifted['accepted_vocal_project']['timing']['measure_timeline']
        bars[0].update(end_tick=1440,end_seconds=1.8,meter=[3,4])
        bars[1].update(start_tick=1440,start_seconds=1.8,meter=[5,4])
        for branch, source, expected in (('stems',snap,'measured'),('timed',snap,'reprojected'),('legacy',None,'omitted')):
            with self.subTest(branch=branch):
                candidate = deepcopy(shifted)
                if source is None:
                    old = deepcopy(snap)
                    for row in old['acoustic_v311']['bar_metrics']:
                        row.pop('slice_edges_us')
                    old['acoustic_v311'] = sealed(**{k:v for k,v in old['acoustic_v311'].items() if k!='digest'})
                    old['plan'] = sealed(**{**{k:v for k,v in old['plan'].items() if k!='digest'},
                                           'acoustic_digest':old['acoustic_v311']['digest']})
                    source = sealed(**{k:v for k,v in old.items() if k!='digest'})
                folder = self.root if branch=='stems' else self.root/'absent'
                with self.assertRaisesRegex(ValueError,'拍轴'):
                    dispatch.prepare(deepcopy(candidate),full,[],{dispatch.KEY:source},folder,protocol=8)
                dispatch.prepare(candidate,full,[],{dispatch.KEY:source},folder,protocol=8,reproject_bars=True)
                clock = SongClock(candidate['accepted_vocal_project'])
                updated = dispatch.bind_foreground(candidate[dispatch.KEY],dict(sections=[]),{},clock,source)
                dispatch.validate_snapshot(updated, candidate['accepted_vocal_project'], protocol=8)
                self.assertEqual(updated['acoustic_v311']['bar_cqt_status'],expected)
                self.assertNotEqual(updated['plan']['clock_digest'],source['plan']['clock_digest'])
                self.assertEqual(updated['acoustic_v311']['bar_metrics'][0]['slice_edges_us'][-1],1_800_000)

    def test_snapshot_rejects_noisy_donors_cycles_clarity_and_forged_quantization(self):
        work, c, full, obs = self._inputs()
        dispatch.prepare(work,full,[obs],None,self.root,protocol=8)
        snap = dispatch.bind_foreground(work[dispatch.KEY],dict(sections=[]),{},c)
        for kind in ('noisy','cyclic','clarity','slot','anchors','protected','cosine'):
            with self.subTest(kind=kind):
                plan = deepcopy(snap['plan'])
                match = plan['phrase_matches'][0]
                pair = match['pairs'][0]
                if kind == 'noisy':
                    plan['replaced_noisy_ids'] = pair['donor_observation_refs'][:1]
                elif kind == 'clarity':
                    pair['donor_clarity'] = 1.
                elif kind == 'slot':
                    donor = next(n for n in plan['guitar_onsets'] if n['observation_ref']==pair['donor_observation_refs'][1])
                    donor['start_tick'] += 120
                elif kind == 'anchors':
                    donor = pair['donor_observation_refs'][:1]
                    pair.update(evidence=dict(method='independent_onsets',independent_onsets=2),
                                donor_observation_refs=donor)
                elif kind == 'protected':
                    plan['recovery_protection'].append(dict(
                        start_tick=pair['donor_start_tick'], end_tick=pair['donor_start_tick']+60, reason='protected'))
                elif kind == 'cosine':
                    pair['evidence']['cosine'] = .715
                else:
                    reversed_pairs = []
                    for data in match['pairs']:
                        other = dict(data)
                        for field in ('measure','start_tick','end_tick','clarity'):
                            other['donor_'+field],other['target_'+field] = data['target_'+field],data['donor_'+field]
                        other['donor_observation_refs'] = [n['observation_ref'] for n in plan['guitar_onsets']
                                                           if other['donor_start_tick']<=n['start_tick']<other['donor_end_tick']]
                        reversed_pairs.append(other)
                    plan['phrase_matches'].append(dict(match,id='match_reverse',pairs=reversed_pairs))
                signed_plan = sealed(**{k:v for k,v in plan.items() if k!='digest'})
                forged = sealed(**{**{k:v for k,v in snap.items() if k!='digest'},'plan':signed_plan})
                with self.assertRaisesRegex(ValueError,'phrase_matches|quantized_slot'):
                    dispatch.validate_snapshot(forged,work['accepted_vocal_project'],protocol=8)

    def test_snapshot_rechecks_weak_slide_energy_even_if_the_probe_was_resealed(self):
        work, c, full, obs = self._inputs()
        rows = deepcopy(obs['events'])
        a, b = rows[2:4]
        b['rise_db'] = -2.
        obs = sealed(**{**{k:v for k,v in obs.items() if k != 'digest'}, 'events':rows})
        evidence = probe(a, b, glide=.92)
        packet = features.extract_acoustic_v311(c.project, work['shared_analysis'], obs,
                                                self.root, pair_probes=[evidence])
        with patch('strum_transcription_evidence.capture_acoustic_v311', return_value=packet):
            dispatch.prepare(work, full, [obs], None, self.root, protocol=8)
        snap = dispatch.bind_foreground(work[dispatch.KEY], dict(sections=[]), {}, c)
        plan = deepcopy(snap['plan'])
        edge, = [r for r in plan['legato_candidates'] if r['from_ref'] == a['id']]
        self.assertEqual(edge['kind'], 'slide')
        self.assertNotIn(edge['to_ref'], plan['guitar_attacks'])
        alleged = dict(evidence, predecessor_drop_db=.1)
        packet = sealed(**{**{k:v for k,v in packet.items() if k != 'digest'}, 'pair_probes':[alleged]})
        edge['evidence'] = dict(alleged, method='pair_probe')
        plan['acoustic_digest'] = packet['digest']
        plan = sealed(**{k:v for k,v in plan.items() if k != 'digest'})
        forged = sealed(**{**{k:v for k,v in snap.items() if k != 'digest'}, 'plan':plan, 'acoustic_v311':packet})
        with self.assertRaisesRegex(ValueError, 'legato_candidates.pair_probe'):
            dispatch.validate_snapshot(forged, work['accepted_vocal_project'], protocol=8)

    def test_registry_and_byte_exact_read_only_replay(self):
        self.assertEqual(policy.CURRENT, '3.12')
        self.assertEqual((policy.voice_for('3.11'), policy.right_hand_for('3.11'),
                          policy.pure_strum_policy_for('3.11'), policy.performance_protocol_for('3.11'),
                          policy.shared_plan_version_for(8)), ('3.3', 'v2.7', 4, 8, 5))
        for version in ('3.11', 'v2.7', 8):
            for accepts in (policy.uses_shared_plan, policy.uses_precise_plan, policy.uses_v310_plan,
                            policy.uses_v311_plan, policy.is_vocal_right_hand):
                self.assertTrue(accepts(version))
        work, c, full, obs = self._inputs()
        first = deepcopy(work)
        dispatch.prepare(first, full, [obs], None, self.root, protocol=8)
        snap = dispatch.bind_foreground(first[dispatch.KEY], dict(sections=[]), {}, c)
        dispatch.validate_snapshot(snap, first['accepted_vocal_project'], protocol=8)
        self.assertEqual(snap['observations'], obs)
        self.assertEqual(len(snap['plan']['recovery_events']), 2)
        self.assertLess(len(snap['acoustic_v311']['bar_cqt_db'].encode()), 100_000)
        self.assertEqual((snap['version'], snap['plan']['version']), (8, 5))
        self.assertEqual(len(list(precise.event_rows(snap, c))), len(obs['events']))
        self.assertEqual(snap['acoustic_v311']['bar_metrics'][0]['vocal_rms_db'], -96.)
        serialized = json.dumps(snap, ensure_ascii=False)
        stored = json.loads(serialized)
        with ExitStack() as stack:
            for name in ('soundfile.read', 'soundfile.SoundFile', 'accompaniment_plan_v38.measure_vocal',
                         'strum_transcription_evidence.capture_acoustic_v311'):
                stack.enter_context(patch(name, side_effect=AssertionError(name)))
            dispatch.prepare(work, full, [], {dispatch.KEY: stored}, self.root / 'absent', protocol=8)
            replay = dispatch.bind_foreground(work[dispatch.KEY], dict(sections=[]), {}, c, stored)
            self.assertEqual(json.dumps(replay, ensure_ascii=False), serialized)
            dispatch.validate_snapshot(replay, protocol=8)

        def reseal(value):
            return sealed(**{k: v for k, v in value.items() if k != 'digest'})

        altered = deepcopy(snap)
        altered['acoustic_v311']['digest'] = '0' * 64
        with self.assertRaises(ValueError):
            dispatch.validate_snapshot(reseal(altered), protocol=8)
        for forged in ('recovery_ref', 'ordinary_wrong_donor', 'fake_observed_copy'):
            with self.subTest(forged=forged):
                altered = deepcopy(snap)
                event = altered['plan']['recovery_events'][0]
                if forged == 'fake_observed_copy':
                    event['target_observation_refs'] = [obs['events'][-1]['id']]
                else:
                    event['donor_observation_refs'] = [event['id'] if forged == 'recovery_ref' else obs['events'][-1]['id']]
                altered['plan'] = reseal(altered['plan'])
                with self.assertRaises(ValueError):
                    dispatch.validate_snapshot(reseal(altered), protocol=8)
