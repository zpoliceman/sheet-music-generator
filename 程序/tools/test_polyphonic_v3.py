"""Regression tests at the v3 cache, gate and final guitar boundaries."""
from copy import deepcopy
import gzip
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
from instrumental_arrangement_v2 import _lead_rows, rebuild_instrumentals_v2
from instrumental_entry_gate import build_entry_gate, instrument_sections
from instrumental_fingerstyle_v2 import add_texture
from instrumental_rhythm_v2 import _verify_final_attacks
from polyphonic_ir_v3 import (VIEWS, StereoAnalyzer, build_clean_events, cache_key, cache_policy,
                              load_ymt3_cache, song_observations)
from test_instrumental_v2 import fixture, observed, span
from test_instrumental_v2_texture import chord, interval
from test_instrumental_rhythm_v2 import note
from voice_decomposition_v3 import _echo_blocked, decompose_section_voices


def model_note(start, view, pitch=60):
    return dict(start=start, end=start+.24, view=view, pitch=pitch, program=0, family='piano',
                source_stem='accompaniment' if view == 'acc_mid' else 'other')


class PhysicalEventTests(unittest.TestCase):
    def test_cache_missing_corrupt_digest_binding_and_separate_source_clocks(self):
        bindings = {'other': {'sha256': 'a'*64, 'offset_seconds': .25},
                    'accompaniment': {'sha256': 'b'*64, 'offset_seconds': -.5}}
        policy = cache_policy('a'*64, 'b'*64)
        key = cache_key(policy)
        tracks = {view: [] for view in VIEWS}
        tracks['other_mid'] = [model_note(1., 'other_mid')]
        tracks['acc_mid'] = [model_note(1.75, 'acc_mid')]
        valid = dict(schema_version=1, binding=policy, key=key, tracks=tracks)
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cache = folder / f'ymt3_v1_{key}.json.gz'
            self.assertIsNone(load_ymt3_cache(bindings, folder))

            def write(payload):
                data = gzip.compress(json.dumps(payload).encode(), mtime=0)
                cache.write_bytes(data)
                return hashlib.sha256(data).hexdigest()

            digest = write(valid)
            loaded = load_ymt3_cache(bindings, folder, expected_sha256=digest)
            self.assertEqual(loaded['cache_sha256'], digest)
            translated = list(song_observations(loaded, bindings))
            self.assertEqual([(r['start'], r['end']) for r in translated], [(1.25, 1.49)]*2)
            self.assertEqual(set(build_clean_events(translated, self)[0]['views']), {'other_mid', 'acc_mid'})
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                load_ymt3_cache(bindings, folder, expected_sha256='0'*64)
            with patch('polyphonic_ir_v3._shipped_digests', return_value={key: digest}):
                changed = deepcopy(valid)
                changed['tracks']['other_mid'][0]['pitch'] += 1
                write(changed)
                with self.assertRaisesRegex(ValueError, 'SHA-256'):
                    load_ymt3_cache(bindings, folder)
            write(valid)
            cache.write_bytes(cache.read_bytes()[:-8])
            with self.assertRaises(ValueError):
                load_ymt3_cache(bindings, folder)
            cache.write_bytes(gzip.compress(b'{incomplete', mtime=0))
            with self.assertRaises(ValueError):
                load_ymt3_cache(bindings, folder)
            for bad in (dict(valid, schema_version=2), dict(valid, key='wrong'),
                        dict(valid, binding=dict(policy, other_sha256='c'*64)),
                        dict(valid, tracks={'other_mid': []})):
                write(bad)
                with self.assertRaises(ValueError):
                    load_ymt3_cache(bindings, folder)

    @staticmethod
    def measure_note(seconds, pitch):
        return dict(pan=0., e_l=.02, e_r=.02, rise_dom=.8, rise_l=.8, rise_r=.8,
                    rel_e=.8, oct_below_ratio=.1)

    def test_non_chain_cluster_and_view_order_and_vote_deduplication(self):
        rows = [model_note(0., 'other_mid'), model_note(.05, 'acc_mid'),
                model_note(.05, 'acc_mid'), model_note(.10, 'other_mid')]
        original = build_clean_events(rows, self)
        self.assertEqual(len(original), 2)
        self.assertEqual([set(row['views']) for row in original],
                         [{'other_mid', 'acc_mid'}, {'other_mid'}])
        self.assertEqual(original, build_clean_events(rows[::-1], self))
        self.assertEqual(original, build_clean_events([rows[2], rows[0], rows[3], rows[1]], self))

    def test_target_channel_release_and_second_attack_in_both_time_directions(self):
        rate = 44100
        t = np.arange(rate) / rate
        carrier = .2 * np.sin(2*np.pi*440*t)
        first, second = dict(start=.30, pitch=69), dict(start=.48, pitch=69)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / 'stereo.wav'
            for replucked in (False, True):
                envelope = np.where((t >= .30) & (t < .65), np.exp(-2*(t-.30)), 0.)
                if replucked:
                    envelope[(t >= .36) & (t < .48)] = 0
                    envelope[t >= .48] = np.exp(-5*(t[t >= .48]-.48))
                sf.write(path, np.column_stack((carrier*0., carrier*envelope)), rate)
                analysis = StereoAnalyzer(path, 0., 0., 1.)
                self.assertEqual(_echo_blocked(second, [first], analysis, 'R'), not replucked)
                self.assertEqual(_echo_blocked(first, [second], analysis, 'R'), not replucked)

    def test_stereo_piano_keeps_descending_melody_over_pedaled_inner_voice(self):
        class StereoInput:
            has_stereo = True

        primary = [dict(start=t, end=t+.8, pitch=p, family='piano', pan=pan, views={'other_mid'})
                   for t,p,pan in [(0.,87,-.8), (.15,82,.8), (.30,73,-.8), (.50,80,.8)]]
        # Seven later attacks make the channels clearly separable, but the
        # foreground count is entirely piano and the right hand stays unified.
        primary.extend(dict(start=1.+i, end=1.3+i, pitch=78+i%3, family='piano',
                            pan=.8 if i%2 else -.8, views={'other_mid'}) for i in range(7))
        result = decompose_section_voices(primary, StereoInput(), [], None, [], allow_basic_pitch=False)
        self.assertEqual(result['stream_meta']['mode'], 'unified_piano')
        self.assertEqual([e['pitch'] for e in result['lead_voice'][:3]], [87, 82, 80])
        self.assertEqual([e['pitch'] for e in result['inner_voices']], [73])


class GateTests(unittest.TestCase):
    def test_reopened_edge_reaches_first_existing_slot_without_extending_texture(self):
        p = fixture()
        shared, vocal, guitar = p['shared_analysis'], p['accepted_vocal_project'], p['arrangements']['guitar']
        clock = SongClock(vocal)
        bars = vocal['timing']['measure_timeline']
        first = dict(allowed_onset_intervals=[span(716, 1920)], ringout_intervals=[span(360, 716)],
                     rest_intervals=[span(0, 360)], texture_activity_intervals=[span(360, 1920)],
                     texture_attacks=[clock.seconds(t) for t in (480, 720, 960, 1200)])
        second = build_entry_gate(shared, vocal, guitar, initial_gate=first,
            verified_lead_attacks=[dict(section_id='intro1', start_seconds=clock.seconds(t)) for t in (480, 712)])
        attack = dict(observed(712, 63), polyphonic_event_id='poly_v3_00001', verified_attack=True)
        dropped = []
        placed = _lead_rows([attack], second['allowed_onset_intervals'], second['rest_intervals'],
                            shared['sections'], [], bars, clock, dropped, second['lead_opened_intervals'])
        self.assertEqual(dropped, [])
        self.assertEqual([row['start_tick'] for row in placed], [720])
        self.assertEqual(second['texture_onset_intervals'], first['allowed_onset_intervals'])

        def texture(allowed):
            return add_texture(guitar, bars, [], [], allowed, [chord(0, 1920)],
                               [{'tick': 0, 'position': 1}], clock, {},
                               activity=second['texture_activity_intervals'], source_attacks=second['texture_attacks'])

        self.assertIn(480, [row['start_tick'] for row in texture(second['allowed_onset_intervals'])])
        self.assertNotIn(480, [row['start_tick'] for row in texture(second['texture_onset_intervals'])])

    def test_second_pass_opens_only_matching_ringout_and_keeps_backing(self):
        p = fixture()
        shared, vocal, guitar = p['shared_analysis'], p['accepted_vocal_project'], p['arrangements']['guitar']
        shared['sections'][0].update(kind='instrumental', id='i')
        clock = SongClock(vocal)
        self.assertEqual([s['section_id'] for s in instrument_sections(shared, clock)], ['i'])
        curves = {'mix': {}}
        states = [(0., .5, 'rest'), (.5, 1., 'allowed_onset'), (1., 2., 'ringout')]
        activity = [(.5, .9, 'texture_activity')]
        with patch('instrumental_entry_gate.resolve_sources', return_value=curves), \
             patch('instrumental_entry_gate.features', return_value={}), \
             patch('instrumental_entry_gate._decisions', return_value=states), \
             patch('instrumental_entry_gate._backing_activity', return_value=(states, activity, [.55])) as backing:
            first = build_entry_gate(shared, vocal, guitar)
            old = deepcopy(first)
            second = build_entry_gate(shared, vocal, guitar, initial_gate=first,
                verified_lead_attacks=[dict(section_id='i', start_seconds=x) for x in (.2, 1.25)] +
                                      [dict(section_id='wrong_section', start_seconds=1.7)])
            backing.assert_called_once()
        self.assertEqual(first, old)
        for key in ('rest_intervals', 'texture_attacks', 'texture_activity_intervals'):
            self.assertEqual(first[key], second[key])
        self.assertEqual(first['allowed_onset_intervals'], second['texture_onset_intervals'])
        self.assertEqual([r['start_seconds'] for r in second['lead_opened_intervals']], [1.25])
        self.assertTrue(any(r['start_seconds'] <= 1.7 < r['end_seconds'] for r in second['ringout_intervals']))

    def test_final_checker_rejects_attack_outside_allowed_union_and_empty_action(self):
        attack = note(480, role='instrumental_melody')
        p = fixture([attack])
        p['shared_analysis']['sections'][0]['kind'] = 'instrumental'
        gate = dict(allowed_onset_intervals=[span(0, 360)], ringout_intervals=[], rest_intervals=[],
                    diagnostics=[attack])
        with self.assertRaises(ValueError):
            _verify_final_attacks(p, gate)
        gate['allowed_onset_intervals'] = [span(0, 1000)]
        p['arrangements']['guitar']['attack_events'] = [dict(start_tick=480, note_ids=[])]
        with self.assertRaises(ValueError):
            _verify_final_attacks(p, gate)


class ArrangementTests(unittest.TestCase):
    def test_four_section_statuses_and_bound_offline_replay(self):
        rows = [note(t, role='instrumental_melody', raw=t, source_melody_id=f'historical_{t}')
                for t in (240, 2160, 4080)]
        p = fixture(rows, count=4)
        p['shared_analysis']['sections'] = [dict(id=f'zone{i}', kind=kind, start_tick=i*1920,
            end_tick=(i+1)*1920, start_seconds=i*2., end_seconds=(i+1)*2.)
            for i, kind in enumerate(('intro', 'interlude', 'outro', 'instrumental'))]
        clock = SongClock(p['accepted_vocal_project'])
        statuses = ['analyzed_empty', 'analyzed_empty', 'no_evidence', 'analyzed_active']
        sections = [dict(s, section_status=status) for s, status in
                    zip(instrument_sections(p['shared_analysis'], clock), statuses)]
        def scope(i, a, b):
            return dict(span(a, b), section_id=sections[i]['section_id'], section=sections[i]['kind'])
        gate = dict(allowed_onset_intervals=[scope(i, i*1920, (i+1)*1920) for i in (1, 2, 3)],
                    rest_intervals=[scope(0, 0, 1920)], ringout_intervals=[], digest='acoustic',
                    source_bindings={'other': {'sha256': 'original-audio'}},
                    texture_activity_intervals=[scope(1, 1920, 3000)], texture_attacks=[2.])
        melody = dict(notes=[dict(observed(6240, 69), section_id='zone3', polyphonic_event_id='poly_v3_001')],
                      bindings={'fixture': True}, digest='v3-events',
                      polyphonic_ir=dict(sections=sections, section_status=dict(zip(
                          (s['section_id'] for s in sections), statuses)), inner_voices=[],
                          lead_voice=[], cache_key='fixture', cache_sha256='fixture'))
        with patch('instrumental_arrangement_v2.build_entry_gate', return_value=gate), \
             patch('instrumental_arrangement_v2.extract_melody', return_value=melody):
            offline_seed = deepcopy(p)
            report = rebuild_instrumentals_v2(p)
        final = p['arrangements']['guitar']['notes']
        self.assertFalse(any(n['start_tick'] < 1920 for n in final))
        self.assertTrue(any(1920 <= n['start_tick'] < 3840 and n['role'] in ('bass', 'harmony') for n in final))
        self.assertEqual([(n['start_tick'], n.get('polyphonic_event_id')) for n in final
                          if n['role'] == 'instrumental_melody'], [(4080, None), (6240, 'poly_v3_001')])
        self.assertEqual(report['replay']['evidence']['melody'], melody)
        one = rebuild_instrumentals_v2(p)
        notes = deepcopy(p['arrangements']['guitar']['notes'])
        two = rebuild_instrumentals_v2(p)
        self.assertEqual(one['digest'], two['digest'])
        self.assertEqual(p['arrangements']['guitar']['notes'], notes)
        self.assertEqual(offline_seed['arrangements']['guitar']['notes'], rows)

    def test_inner_event_ranks_only_playable_non_bass_chord_tones(self):
        p = fixture()
        vocal, guitar = p['accepted_vocal_project'], p['arrangements']['guitar']
        clock = SongClock(vocal)
        bars = vocal['timing']['measure_timeline']
        allowed = [interval(0, 960)]
        chords = [chord(0, 960)]
        inner = [dict(section_id='i', start_seconds=t/960, pitch_midi=64) for t in (0, 240, 480, 720)]

        def play(fixed=(), evidence=inner, grips=chords):
            return add_texture(guitar, bars, [], list(fixed), allowed, grips, [{'tick': 0, 'position': 1}],
                               clock, {}, activity=allowed, source_attacks=[t/960 for t in (0, 240, 480, 720)],
                               inner_voices=evidence)
        target = lambda notes: next(n for n in notes if n['start_tick'] == 240 and n['role'] == 'harmony')
        selected = play()
        self.assertEqual((selected[0]['role'], selected[0]['pitch_midi']), ('bass', 48))
        self.assertEqual(target(selected)['pitch_midi'] % 12, 4)
        locked = note(240, string=4, length=240, locked=True)
        occupied = play([locked])
        self.assertIn(locked, occupied)
        self.assertTrue(all(n['string'] != 4 for n in occupied if n is not locked
                            and n['start_tick'] < locked['end_tick'] and locked['start_tick'] < n['end_tick']))
        for n in occupied:
            self.assertGreaterEqual(n['end_tick']-n['start_tick'], 120)
            self.assertEqual((n['end_tick']-n['start_tick']) % 120, 0)
        self.assertEqual(play(evidence=[]), play(evidence=[dict(inner[1], section_id='elsewhere')]))
        # The preferred pitch class at fret 8 cannot fit a hand in position 1.
        wide = [chord(0, 960, {'5': 3, '3': 8, '2': 1, '1': 0})]
        with_span = play(evidence=[dict(inner[1], pitch_midi=63)], grips=wide)
        self.assertTrue(all(n['fret'] <= 6 for n in with_span))
        # A locked note on the preferred string 60 ticks later makes any
        # accompaniment note on that string too short for one sixteenth.
        future = note(300, string=4, length=240, locked=True)
        self.assertNotEqual(target(play([future]))['string'], 4)


if __name__ == '__main__':
    unittest.main()
