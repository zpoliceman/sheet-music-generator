"""Source-clock drum isolation at the ordinary entry-gate boundary."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

from instrumental_entry_gate import AUDIO, RATE, build_entry_gate, digest_file


class DrumEntryGateTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.vocal = {'timing': {'knots': [{'quarter': 0, 'seconds': 0}, {'quarter': 4, 'seconds': 2}],
                                 'score_start_quarter': 0,
                                 'measure_timeline': [{'start_tick': 0, 'end_tick': 1920}]},
                      'statistics': {'bar_ticks': 1920, 'total_ticks': 1920}, 'quantized_notes': []}
        self.shared = {'sections': [{'id': 'intro', 'kind': 'intro', 'start_tick': 0, 'end_tick': 1920}],
                       'input_binding': {'sources': {}}}

    def bind(self, name, samples, offset=0.):
        path = self.directory / f'{name}.wav'
        sf.write(path, samples, RATE, subtype='FLOAT')
        self.shared['input_binding']['sources'][name] = {
            'path': str(path), 'offset_seconds': offset, 'sha256': digest_file(path),
        }

    @staticmethod
    def signal(amplitude, frequency):
        samples = np.zeros(2 * RATE)
        elapsed = np.arange(RATE) / RATE
        hit = amplitude * (1 - np.exp(-elapsed / .004)) * np.exp(-elapsed / .19)
        samples[RATE:] = hit * np.sin(2 * np.pi * frequency * elapsed)
        return samples

    @staticmethod
    def has(gate, state, seconds):
        return any(row['start_seconds'] <= seconds < row['end_seconds']
                   for row in gate[state + '_intervals'])

    def gate(self, stems):
        for name, audio in stems.items():
            self.bind(name, audio)
        with patch('instrumental_entry_gate.direct_attacks', return_value={'accompaniment': np.array([1.02])}):
            return build_entry_gate(self.shared, self.vocal, {})

    def test_pure_tonal_gong_cannot_open_default_gate_or_texture(self):
        gong = self.signal(.30, 261.63)
        self.shared['instrumental_melody'] = [{'source_start_seconds': 1.02, 'pitch_midi': 60,
                                                'activation': .90, 'onset_activation': .90}]
        gate = self.gate({'accompaniment': gong, 'mix': gong, 'other': np.zeros_like(gong), 'drums': gong})
        self.assertIn('drums', gate['source_bindings'])
        self.assertNotIn('drums', AUDIO)
        self.assertTrue(self.has(gate, 'rest', 1.02))
        self.assertFalse(gate['allowed_onset_intervals'])
        self.assertFalse(gate['texture_attacks'])
        self.assertFalse(gate['texture_activity_intervals'])

    def test_stronger_simultaneous_drum_preserves_tonal_guitar_and_bass(self):
        drum = self.signal(.30, 261.63)
        silence = np.zeros_like(drum)
        for name, pitch_hz in [('other', 329.63), ('bass', 98.00)]:
            with self.subTest(stem=name):
                pitched = self.signal(.025, pitch_hz)
                stems = {'other': silence, 'drums': drum, 'accompaniment': pitched + drum, 'mix': pitched + drum}
                stems[name] = pitched
                gate = self.gate(stems)
                self.assertTrue(self.has(gate, 'allowed_onset', 1.04))
                self.assertIn(1.02, gate['texture_attacks'])
                self.assertTrue(self.has(gate, 'texture_activity', 1.04))

    def test_nonoverlapping_or_missing_drum_waveform_keeps_accompaniment_fallback(self):
        tone = self.signal(.30, 261.63)
        self.bind('drums', tone, offset=3.)
        gate = self.gate({'other': np.zeros_like(tone), 'accompaniment': tone})
        self.assertTrue(self.has(gate, 'allowed_onset', 1.02))
        self.assertIn(1.02, gate['texture_attacks'])
        (self.directory / 'drums.wav').unlink()
        self.assertNotIn('drums', build_entry_gate(self.shared, self.vocal, {})['source_bindings'])

    def test_common_coverage_uses_song_time_for_shifted_drums(self):
        gong = self.signal(.30, 261.63)
        self.bind('drums', gong[RATE // 4:], offset=.25)
        gate = self.gate({'other': np.zeros_like(gong), 'accompaniment': gong})
        self.assertEqual(gate['source_bindings']['drums']['offset_seconds'], .25)
        self.assertTrue(self.has(gate, 'rest', 1.02))
        self.assertFalse(gate['texture_attacks'])

    def test_drum_after_tonal_attack_keeps_tail_without_new_opening(self):
        drum = self.signal(.30, 261.63)
        guitar = np.roll(self.signal(.045, 329.63), -RATE // 5)
        for name, samples in [('drums', drum), ('other', guitar), ('accompaniment', drum + guitar)]:
            self.bind(name, samples)
        with patch('instrumental_entry_gate.direct_attacks', return_value={'accompaniment': np.array([.82, 1.02])}):
            gate = build_entry_gate(self.shared, self.vocal, {})
        self.assertTrue(self.has(gate, 'allowed_onset', .83))
        self.assertTrue(self.has(gate, 'ringout', 1.02))
        self.assertNotIn(1.02, gate['texture_attacks'])

    def test_present_drum_binding_digest_mismatch_uses_existing_error(self):
        self.bind('drums', self.signal(.30, 261.63))
        self.shared['input_binding']['sources']['drums']['sha256'] = '0' * 64
        with self.assertRaisesRegex(ValueError, 'SHA-256 不符: drums'):
            build_entry_gate(self.shared, self.vocal, {})

    def test_verified_rescue_opens_one_writable_slot_without_texture_change(self):
        span = {'section': 'intro', 'section_id': 'intro', 'start_tick': 0, 'end_tick': 1920,
                'start_seconds': 0., 'end_seconds': 2.}
        initial = {'allowed_onset_intervals': [], 'ringout_intervals': [span], 'rest_intervals': [],
                   'texture_activity_intervals': [span], 'texture_attacks': []}
        revised = build_entry_gate(self.shared, self.vocal, {}, initial_gate=initial,
                                   verified_lead_attacks=[{'section_id': 'intro', 'start_seconds': 1.01,
                                                           'rescue_verified': True}])
        self.assertEqual([(r['start_tick'], r['end_tick']) for r in revised['lead_opened_intervals']], [(960, 1080)])
        self.assertEqual(revised['texture_onset_intervals'], initial['allowed_onset_intervals'])
        self.assertEqual(revised['texture_activity_intervals'], initial['texture_activity_intervals'])


if __name__ == '__main__':
    unittest.main()
