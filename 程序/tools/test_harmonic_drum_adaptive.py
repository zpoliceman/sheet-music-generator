from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

from accompaniment_analysis import (Features, HARMONY_SOURCE_WEIGHTS, SongClock, build_harmony_windows,
                                    feature_cache_token)
from harmonic_drum_adaptive import (POLICY, InvalidHarmonyInput, accompaniment_retention, is_current,
                                   read_cached_feature, read_drums, refresh_shared, replay_evidence, window_energy)
from harmony_v2_guitar import _digest
from harmony_v2_theory import acoustic_evidence
from instrumental_finalization_v2 import bind_print_voice, finish_generated_guitar, replay_final_project
from instrumental_rhythm_v2 import prepare_default_instrumentals
from score_export import key_definition
from test_harmony_v2_round3 import fixture


def feature(pitch, energy, times=None):
    times = np.arange(0, 3, .1) if times is None else times
    pitches = np.zeros((73, len(times)))
    if pitch is not None:
        pitches[pitch - 24] = 1.
    return Features(times, pitches, np.full(len(times), energy), np.zeros(len(times)), [], {})


def save_feature(folder, source, f):
    path = folder / (feature_cache_token(source['sha256']) + '.npz')
    np.savez(path, times=f.times, activations=f.activations, rms=f.rms, flux=f.flux)
    meta = dict(version=1, source_sha256=source['sha256'], npz_sha256=sha256(path.read_bytes()).hexdigest(),
                attacks=f.attacks)
    path.with_suffix('.json').write_text(json.dumps(meta), encoding='utf8')
    return path


def source(path, samples, offset=0.):
    sf.write(path, samples, 8000, subtype='FLOAT')
    return dict(path=str(path), sha256=sha256(path.read_bytes()).hexdigest(), offset_seconds=offset)


def source_project(folder):
    project = fixture()
    p = project['shared_analysis']
    voice = project['accepted_vocal_project']
    voice['inputs'] = dict(mix_audio_sha256='synthetic')
    voice['notation']['key'] = key_definition('C')
    p.update(timing=deepcopy(voice['timing']), statistics=deepcopy(voice['statistics']))
    p['sections'][0].update(kind='intro', start_seconds=0, end_seconds=2)
    guitar = project['arrangements']['guitar']
    guitar.update(instrument='guitar', attack_events=[], hand_positions=[])
    guitar['configuration']['maximum_fret'] = 20
    t = np.arange(16000) / 8000
    music = .2 * np.sin(2 * np.pi * 440 * t) * np.exp(-4 * (t-.5)) * (t >= .5)
    sources = {
        'accompaniment': source(folder/'accompaniment.wav', music),
        'drums': source(folder/'drums.wav', np.full(t.size, .1)),
    }
    p['input_binding'] = dict(sources=sources, duration_seconds=2.)
    cache = folder/'features'
    cache.mkdir()
    cached = save_feature(cache, sources['accompaniment'], feature(60, .03))
    path = folder/'project.json'
    path.write_text(json.dumps(project), encoding='utf8')
    return project, path, cached


class Arm4Tests(unittest.TestCase):
    def test_retention_at_start_midpoint_and_end(self):
        for ratio, expected in ((0.20, 1.), (0.375, .5), (0.55, 0.)):
            self.assertAlmostEqual(accompaniment_retention(ratio), expected, places=15)

    def test_zero_harmonic_rms_does_not_use_accompaniment_rms(self):
        rows = [dict(start_tick=0, end_tick=480, harmonic_rms=0., accompaniment_rms=1.),
                dict(start_tick=480, end_tick=960, accompaniment_rms=1.)]
        observed = acoustic_evidence(dict(harmony_windows=rows))
        np.testing.assert_array_equal(observed.active, [False, True])

    def test_quality_without_valid_other_and_with_six_tracks(self):
        from harmonic_low_register import quality_window as v2
        from harmonic_source_quality import quality_window as v1

        tracks = dict(other=feature(72, .01), accompaniment=feature(65, .2), mix=feature(62, .2),
                      six_guitar=feature(64, .05), six_piano=feature(65, .04), six_other=feature(67, .03),
                      bass=feature(33, .001))
        expected = {'other': .30, 'six_guitar': .14, 'six_piano': .14, 'six_other': .08}
        for quality in (v1, v2):
            with self.subTest(quality=quality.__module__):
                _, _, active, chord, mid, bass, audit = quality(tracks, 0., .5, HARMONY_SOURCE_WEIGHTS, keep_acc=0.)
                self.assertEqual(active, expected)
                self.assertEqual(chord[2], 0.)
                self.assertEqual(mid[5], expected['six_piano'] / sum(expected.values()))
                self.assertEqual(bass.sum(), 0.)
                self.assertAlmostEqual(audit['bass']['rms_floor'], .003)
                invalid = {**tracks, 'other': feature(None, .0001)}
                result = quality(invalid, 0., .5, HARMONY_SOURCE_WEIGHTS, keep_acc=0.)
                self.assertNotIn('other', result[2])
                self.assertEqual(result[2]['accompaniment'], .26)
                np.testing.assert_array_equal(result[3], quality(invalid, 0., .5, HARMONY_SOURCE_WEIGHTS)[3])

    def test_drum_offsets_and_window_clipping(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'drums.wav'
            data = np.repeat([.25, .5, .75, 1.], 4000)
            plus = read_drums(source(path, data, .5))
            self.assertEqual(plus.rms(0., .5), 0.)
            self.assertEqual(plus.rms(.25, .75), .25)
            self.assertEqual(plus.rms(2.25, 3.), 1.)
            self.assertEqual(plus.rms(2.5, 4.), 0.)
            minus = read_drums(source(path, data, -.5))
            self.assertEqual(minus.rms(0., .5), .5)
            self.assertEqual(minus.rms(1.5, 2.), 0.)
            with self.assertRaisesRegex(InvalidHarmonyInput, 'SHA-256'):
                read_drums(dict(path=str(path), sha256='0' * 64))

    def test_pure_bass_and_partial_last_beat_keep_original_accompaniment_energy(self):
        with TemporaryDirectory() as tmp:
            drums = read_drums(source(Path(tmp)/'drums.wav', np.r_[np.ones(8000), np.zeros(8000)]))
            vocal = fixture()['accepted_vocal_project']
            vocal['notation']['key'] = key_definition('C')
            vocal['statistics']['total_ticks'] = 1080
            clock = SongClock(vocal)
            tracks = dict(accompaniment=feature(None, .2), bass=feature(33, .125))
            windows, segments = build_harmony_windows(tracks, clock, 2., 2, drums)
            self.assertEqual([(w['start_tick'], w['end_tick']) for w in windows], [(0,480), (480,960), (960,1080)])
            self.assertEqual([w['drum_rms'] for w in windows], [1., 1., 0.])
            self.assertEqual([w['harmonic_rms'] for w in windows], [.125] * 3)
            self.assertAlmostEqual(windows[-1]['accompaniment_rms'], .2)
            self.assertEqual(windows[-1]['bass_chroma'][9], 1.)
            self.assertFalse(windows[-1]['below_harmonic_analysis_energy_floor'])
            self.assertEqual(segments[-1]['end_tick'], 1080)
            no_bass = dict(accompaniment=tracks['accompaniment'], other=feature(None, 0.))
            silent, _ = build_harmony_windows(no_bass, clock, 2., 2, drums)
            self.assertTrue(all(w['harmonic_rms'] == 0. and w['below_harmonic_analysis_energy_floor'] for w in silent))
            self.assertEqual(window_energy({'accompaniment': tracks['accompaniment']}, drums, 0., .5, .2)['harmonic_rms'], .2)

    def test_idempotence_and_read_only_cache_miss(self):
        with TemporaryDirectory() as tmp:
            project, _, cache = source_project(Path(tmp))
            original = _digest(project)
            shared, vocal = project['shared_analysis'], project['accepted_vocal_project']
            missing = cache.parent/'missing'
            self.assertIs(refresh_shared(shared, vocal, (missing,)), shared)
            with self.assertRaisesRegex(FileNotFoundError, 'CQT'):
                refresh_shared(shared, vocal, (missing,), require_inputs=True)
            self.assertFalse(missing.exists())
            refreshed = refresh_shared(shared, vocal, (cache.parent,))
            self.assertEqual(original, _digest(project))
            project['shared_analysis'] = refreshed
            self.assertTrue(is_current(refreshed))
            self.assertEqual(refreshed['method']['harmonic_drum_adaptive'], POLICY)
            before = _digest(project)
            with patch('harmonic_drum_adaptive.read_drums', side_effect=AssertionError('read twice')):
                project['shared_analysis'] = refresh_shared(refreshed, vocal, (cache.parent,))
            self.assertEqual(before, _digest(project))

    def test_invalid_cache_raises_for_bad_digest_archive_and_arrays(self):
        with TemporaryDirectory() as tmp:
            project, _, path = source_project(Path(tmp))
            shared, vocal = project['shared_analysis'], project['accepted_vocal_project']
            audio = shared['input_binding']['sources']['accompaniment']
            meta_path = path.with_suffix('.json')
            meta = json.loads(meta_path.read_bytes())
            for field in ('npz_sha256', 'source_sha256'):
                with self.subTest(field=field):
                    meta_path.write_text(json.dumps({**meta, field: '0' * 64}), encoding='utf8')
                    with self.assertRaisesRegex(InvalidHarmonyInput, 'SHA-256'):
                        refresh_shared(shared, vocal, (path.parent,))
            original = path.read_bytes()
            path.write_bytes(b'broken npz')
            meta.pop('npz_sha256')
            meta_path.write_text(json.dumps(meta), encoding='utf8')
            with self.assertRaisesRegex(InvalidHarmonyInput, 'CQT 缓存损坏'):
                refresh_shared(shared, vocal, (path.parent,))
            path.write_bytes(original)
            with self.assertRaisesRegex(InvalidHarmonyInput, 'SHA-256'):
                read_cached_feature(audio, path.parent, expected_npz_sha256='0' * 64)
            for defective, message in ((feature(60, 1., np.array([0., .1, .1])), '严格递增'),
                                       (feature(60, float('nan')), '非有限')):
                save_feature(path.parent, audio, defective)
                with self.assertRaisesRegex(InvalidHarmonyInput, message):
                    read_cached_feature(audio, path.parent)
            defective = feature(60, .3)
            defective.activations = defective.activations[:-1]
            save_feature(path.parent, audio, defective)
            with self.assertRaisesRegex(InvalidHarmonyInput, '维度'):
                read_cached_feature(audio, path.parent)
            save_feature(path.parent, audio, feature(60, .03))
            source(Path(audio['path']), np.zeros(100))
            with self.assertRaisesRegex(InvalidHarmonyInput, '源音频 SHA-256'):
                refresh_shared(shared, vocal, (path.parent,))

    def test_historical_and_offline_arm4_replay(self):
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            legacy, path, cache = source_project(folder)
            original = path.read_bytes()
            digest = sha256(original).hexdigest()
            route = folder/'repeat_plan.json'
            upgraded = deepcopy(legacy)
            prepare_default_instrumentals(legacy, source_dir=folder)
            bind_print_voice(legacy, path, digest, route)
            binding = legacy['arrangements']['guitar']['instrumental_voice_replay']
            self.assertNotIn('harmony_evidence', binding)

            def replay(project):
                guitar = project['arrangements']['guitar']
                result, report = replay_final_project(project['shared_analysis'], project['accepted_vocal_project'], guitar)
                self.assertTrue(report['instrumental_arrangement_replayed'])
                return result

            self.assertFalse(is_current(replay(legacy)['shared_analysis']))
            vocal = upgraded['accepted_vocal_project']
            shared = refresh_shared(upgraded['shared_analysis'], vocal, (cache.parent,))
            upgraded['shared_analysis'] = shared
            generated = deepcopy(upgraded)
            finish_generated_guitar(generated, folder, folder,voice_policy_version='3.2')
            prepare_default_instrumentals(upgraded, source_dir=folder)
            guitar = upgraded['arrangements']['guitar']
            guitar['instrumental_voice_replay'] = deepcopy(binding)
            bind_print_voice(upgraded, path, digest, route, harmony_evidence=replay_evidence(shared, vocal))
            self.assertIn('harmony_evidence', guitar['instrumental_voice_replay'])
            self.assertIn('instrumental_evidence', guitar['instrumental_voice_replay'])
            cache.unlink()
            (folder/'drums.wav').unlink()
            with patch('harmonic_drum_adaptive.read_cached_feature', side_effect=AssertionError('external CQT read')):
                self.assertTrue(is_current(replay(upgraded)['shared_analysis']))
                self.assertTrue(is_current(replay(generated)['shared_analysis']))
            corrupted = deepcopy(upgraded)
            corrupted['arrangements']['guitar']['instrumental_voice_replay']['harmony_evidence']['windows'][0]['keep_acc'] = -1.
            with self.assertRaisesRegex(InvalidHarmonyInput, 'SHA-256'):
                replay(corrupted)
            self.assertEqual(path.read_bytes(), original)

    def test_print_fingerprint_includes_arm4_and_v31_and_respects_saved_selection(self):
        html = Path(__file__).resolve().parents[1]/'HTML'
        with patch.object(sys, 'path', [str(html), *sys.path]):
            from printing import jobs
        baseline = jobs.print_code_digest()
        for module in ('harmonic_drum_adaptive', 'harmony_v2_theory', 'harmony_v2_guitar',
                       'instrumental_rhythm_v2', 'voice_decomposition_v3', 'polyphonic_ir_v3'):
            with self.subTest(module=module):
                real_sha = jobs.sha
                with patch.object(jobs, 'sha', side_effect=lambda p: 'changed' if p.stem == module else real_sha(p)):
                    self.assertNotEqual(jobs.print_code_digest(), baseline)
        with TemporaryDirectory() as tmp:
            project, _, _ = source_project(Path(tmp))
            self.assertTrue(jobs.needs_arm4_preparation(project))
            project['arrangements']['guitar']['configuration']['right_hand_selection'] = True
            self.assertFalse(jobs.needs_arm4_preparation(project))


if __name__ == '__main__':
    unittest.main()
