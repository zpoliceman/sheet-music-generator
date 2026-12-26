"""Regression checks at the final rhythm, replay and export boundaries."""
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from instrumental_rhythm_v2 import stabilize_instrumental_rhythm_v2 as stabilize
from score_export import read_json, save_json
from test_instrumental_rhythm_v2 import note, score


def gated_score():
    lead = note(240, role='instrumental_melody', melody_accent=True, velocity=101)
    bed = note(240, string=5)
    p = score([lead, bed])
    group = dict(start_tick=240, note_ids=[lead['id'], bed['id']])
    p['arrangements']['guitar']['attack_events'] = [dict(group, kind='strum')]
    p['instrumental_arrangement_v2'] = dict(
        version=2, gate_digest='synthetic', diagnostics=[deepcopy(lead)],
        strum_groups=[deepcopy(group)], rest_intervals=[dict(start_tick=0, end_tick=240)],
        ringout_intervals=[dict(start_tick=360, end_tick=720)])
    return p


class FinalRhythmTests(unittest.TestCase):
    def test_voice_replay_reads_cached_tracks_without_publishing_a_derived_plan(self):
        from instrumental_source_melody import build_source_plan, track_evidence
        vocal = score([])['accepted_vocal_project']
        shared = dict(sections=[],input_binding={'sources':{'other':{'sha256':'audio'}}})
        with TemporaryDirectory() as tmp:
            # Exercise the real digest and cache lookup with a temporary model identity.
            model = Path(tmp)/'model.fixture'
            model.write_bytes(b'test model for cache binding')
            self.enterContext(patch('instrumental_source_melody.MODEL_REL', model))
            folder = Path(tmp)/'missing'
            with self.assertRaises(FileNotFoundError):
                track_evidence('other',shared['input_binding']['sources']['other'],folder,read_only=True)
            self.assertFalse(folder.exists())
            track = dict(source='other', binding={}, path='existing.npz', sha256='frames')
            with patch('instrumental_source_melody.track_evidence',return_value=track):
                original, path = build_source_plan(shared, vocal, tmp, read_only=True)
                self.assertFalse(path.exists())
                written, saved = build_source_plan(shared, vocal, tmp)
                self.assertEqual(original,written)
                self.assertEqual(saved,path)
                self.assertTrue(path.is_file())

    def test_first_score_slot_preserves_the_real_pickup_before_tick_zero(self):
        from instrumental_arrangement_v2 import _lead_rows
        from test_instrumental_v2 import observed, span
        clock = SimpleNamespace(seconds=lambda t:.54 + t/960, tick=lambda s:(s-.54)*960, total_ticks=1920)
        gate = dict(span(0,1920), start_seconds=.05)
        first = dict(observed(0,70), source_start_seconds=.093, source_end_seconds=.41, voice_weight=.5)
        second = dict(observed(120,61), source_start_seconds=.511, source_end_seconds=.74, voice_weight=.9)
        args = ([gate], [], [dict(gate,kind='intro')], [], [gate], clock)
        rows = _lead_rows([second, first], *args)
        self.assertEqual([(n['source_request_pitch_midi'], n['start_tick']) for n in rows],
                         [(70,0), (61,120)])
        second['source_end_seconds'] = .57
        rows = _lead_rows([second, first], *args)
        self.assertEqual([(n['source_request_pitch_midi'], n['start_tick']) for n in rows], [(70,0)])

    def test_guitar_recovers_source_bar_prefix_without_renumbering_accepted_voice(self):
        from guitar_variable_repeat import recovery_grid
        p = score([note(300)], count=3, pickup_ticks=480)
        voice = p['accepted_vocal_project']
        route = deepcopy(voice['timing']['measure_timeline'])
        voice['timing']['measure_timeline'] = [dict(route[-1], number=1)]
        voice['timing']['listening_projection'] = {'output_grid': 'reviewed'}
        original = deepcopy(voice)
        p['shared_analysis']['instrumental_melody'] = [dict(start_tick=300, pitch_midi=69)]
        self.assertIsNone(recovery_grid(p, {'actual_measure_timeline': route}))
        plan = dict(actual_measure_timeline=route, recover_instrumental_prefix=True)
        restored = recovery_grid(p, plan)
        self.assertEqual([b['vocal_measure'] for b in restored], [None,None,1])
        self.assertEqual([{k:v for k,v in b.items() if k!='vocal_measure'} for b in restored], route)
        self.assertEqual(voice, original)
        p['shared_analysis']['instrumental_melody'].clear()
        self.assertIsNone(recovery_grid(p, plan))

    def test_generated_file_and_print_prepare_use_same_acoustic_and_musical_decisions(self):
        import numpy as np
        import soundfile as sf
        from hashlib import sha256
        from instrumental_finalization_v2 import finish_generated_file
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        from test_harmony_v2_round3 import fixture
        p = fixture()
        g = p['arrangements']['guitar']
        g.update(instrument='guitar', attack_events=[], hand_positions=[])
        g['configuration']['maximum_fret'] = 20
        p['shared_analysis']['sections'][0].update(kind='intro', start_seconds=0, end_seconds=2)
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            audio = folder/'mix.wav'
            t = np.arange(16000)/16000
            sf.write(audio, np.r_[np.zeros(8000), .2*np.sin(2*np.pi*440*t)*np.exp(-4*t),
                                  np.zeros(8000)], 16000)
            p['shared_analysis']['input_binding'] = {'sources': {'mix': {
                'path': str(audio), 'sha256': sha256(audio.read_bytes()).hexdigest()}}}
            path = folder/'project.json'
            save_json(path,p)
            prepared = read_json(path)
            fresh = finish_generated_file(path, folder,voice_policy_version='3.2')
            prepare_default_instrumentals(prepared, source_dir=folder)
            from guitar_voice_reduction import require_voice_plan
            self.assertTrue(require_voice_plan(fresh['shared_analysis'], fresh['accepted_vocal_project'],
                                               fresh['arrangements']['guitar'])['instrumental_arrangement_replayed'])
            guitar = dict(fresh['arrangements']['guitar'])
            guitar.pop('instrumental_voice_replay')
            self.assertEqual(prepared['arrangements']['guitar'], guitar)
            for k in ('harmony_v2', 'instrumental_arrangement_v2', 'instrumental_rhythm_v2'):
                self.assertEqual(prepared[k],fresh[k])
            self.assertTrue(fresh['instrumental_arrangement_v2']['diagnostics'])

    def test_source_accents_and_group_survive_stage_b_and_gate_only_change(self):
        p = gated_score()
        guitar = deepcopy(p['arrangements']['guitar'])
        old = stabilize(p)
        self.assertIs(old, stabilize(p))
        p['instrumental_arrangement_v2']['ringout_intervals'][0]['end_tick'] += 1
        new = stabilize(p)
        self.assertNotEqual(new['arrangement_digest'], old['arrangement_digest'])
        self.assertEqual(p['arrangements']['guitar'], guitar)

    def test_changed_gate_checks_attack_release_and_orphan_event(self):
        for name, change in (
                ('sustain', lambda p: p['instrumental_arrangement_v2']['rest_intervals'].append(
                    dict(start_tick=300, end_tick=360))),
                ('attack', lambda p: p['instrumental_arrangement_v2']['ringout_intervals'][0].update(start_tick=240)),
                ('event', lambda p: p['arrangements']['guitar']['attack_events'].append(
                    dict(start_tick=480, note_ids=[]))),
                ('fret', lambda p: p['arrangements']['guitar']['notes'][0].update(fret=13)),
                ('group', lambda p: p['arrangements']['guitar']['attack_events'][0]['note_ids'].pop()),
                ('strum', lambda p: p['arrangements']['guitar']['attack_events'][0].update(kind='pluck')),
                ('accent', lambda p: p['arrangements']['guitar']['notes'][0].update(velocity=45))):
            with self.subTest(name):
                p = gated_score()
                old = deepcopy(stabilize(p))
                change(p)
                with self.assertRaises(ValueError):
                    stabilize(p)
                self.assertEqual(p['instrumental_rhythm_v2'], old)

    def test_performance_wrapper_keeps_post_harmony_report(self):
        from generate_accompaniment import with_performing_edition
        p = gated_score()
        final = stabilize(p)
        p['arrangements']['guitar']['instrumental_expression'] = dict(
            report=dict(instrumental_rhythm_v2={'version': 2, 'source_digest': 'obsolete'}))
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            save_json(directory/'project.json', p)
            with patch('guitar_performing_score.install', return_value=False), \
                    patch('delivery_manifest.write_manifest'):
                with_performing_edition(lambda a: {})(SimpleNamespace(output=directory))
            self.assertEqual(read_json(directory/'project.json')['instrumental_rhythm_v2'], final)

    def test_gated_preview_mutes_the_release_sample_tail(self):
        import numpy as np
        import soundfile as sf
        from accompaniment_export import synthesize
        p = gated_score()
        g = p['arrangements']['guitar']
        g.update(instrument='guitar', instrumental_arrangement_v2={
            'rest_intervals': [dict(start_seconds=.375, end_seconds=.50)]})
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'preview.wav'
            synthesize(path, g, p['accepted_vocal_project'], sample_rate=8000)
            wav, _ = sf.read(path)
            self.assertGreater(np.max(np.abs(wav[2000:3000])), .01)
            self.assertFalse(np.any(wav[3000:4000]))
