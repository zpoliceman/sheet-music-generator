from copy import deepcopy
import json
import unittest

import numpy as np

from accompaniment_analysis import Features, HIGH_MIDI, LOW_MIDI
from guitar_source_bass_acceptance import assess_changed_bass_source, require_changed_bass_source


START_TICK, END_TICK = 78960, 79200
START_SECONDS, END_SECONDS = 113.45, 113.70
OLD_MIDI, NEW_MIDI = 44, 51  # Ab and Eb
LEGACY_POLICY_FIELDS = {
    'minimum_interval_seconds': .15,
    'old_relative_support_at_least': .65, 'new_relative_support_below': .25,
    'bass_low_midi': 24, 'bass_high_midi': 59,
    'attack_skip_seconds': .02, 'attack_window_seconds': .25,
    'upper_voice_maximum_string': 3, 'upper_voice_minimum_gap_semitones': 7,
    'bass_identity_uses_physical_grip_and_original_low_voice': True,
}


def fixture():
    total_ticks = 96000
    vocal = {
        'timing': {'score_start_quarter': 0, 'knots': [
            {'quarter': 0, 'seconds': 0},
            {'quarter': START_TICK / 480, 'seconds': START_SECONDS},
            {'quarter': END_TICK / 480, 'seconds': END_SECONDS},
            {'quarter': total_ticks / 480, 'seconds': 130},
        ]},
        'statistics': {'total_ticks': total_ticks, 'bar_ticks': 1920},
    }
    old_note = dict(id='old-Ab', start_tick=START_TICK, end_tick=END_TICK, pitch_midi=OLD_MIDI,
                    role='bass', string=6, fret=4)
    harmony = dict(start_tick=0, end_tick=total_ticks, name='Ab/Eb', root_pc=8, bass_pc=3)
    source = dict(sha256='a' * 64, offset_seconds=0.)
    baseline = {
        'accepted_vocal_project': vocal,
        'shared_analysis': {'input_binding': {'sources': {'bass': source}}},
        'arrangements': {'guitar': {'notes': [old_note], 'readable_harmony': [harmony]}},
    }
    candidate = deepcopy(baseline)
    candidate['arrangements']['guitar']['notes'][0].update(id='new-Eb', pitch_midi=NEW_MIDI, string=5, fret=6)
    return baseline, candidate, source


class ChangedBassSourceAcceptance(unittest.TestCase):
    def setUp(self):
        self.baseline, self.candidate, self.source = fixture()

    def features(self, window_rms, active_rms=.5):
        times = np.arange(0., 130., .01)
        rms = np.full(times.size, window_rms if active_rms is None else 0.)
        pitches = np.zeros((HIGH_MIDI - LOW_MIDI + 1, times.size))
        features = Features(times, pitches, rms, np.zeros(times.size), [], deepcopy(self.source))
        if active_rms is not None:
            rms[features.window(10., 11.)] = active_rms  # One second of bass in a mostly silent track.
            rms[features.window(START_SECONDS, END_SECONDS)] = window_rms
        pitches[OLD_MIDI - LOW_MIDI] = rms
        pitches[NEW_MIDI - LOW_MIDI] = .2 * rms
        return features

    def assess(self, features):
        return assess_changed_bass_source(self.candidate, self.baseline, features)

    def assert_inactive(self, result, window_rms, reference_rms):
        self.assertTrue(result['valid'])
        self.assertTrue(result['source_features_used'])
        self.assertEqual(result['conflict_interval_count'], 0)
        self.assertEqual(result['errors'], [])
        self.assertEqual(result['unresolved'], [])
        rows = result['changed_intervals']
        self.assertEqual([row['observation_window_kind'] for row in rows],
                         ['whole_actual_overlap', 'actual_attack_onset'])
        for row in rows:
            self.assertEqual(row['ticks'], [START_TICK, END_TICK])
            self.assertEqual(row['observation'], 'source_bass_inactive_in_window')
            self.assertFalse(row['substantial_new_source_conflict_clue'])
            self.assertIs(row['source_bass_active'], False)
            self.assertAlmostEqual(row['source_bass_window_rms'], window_rms)
            self.assertAlmostEqual(row['source_bass_reference_rms'], reference_rms)
        self.assertIs(require_changed_bass_source(self.candidate, result), result)

    def test_noise_floor_cannot_make_normalized_chroma_conflict(self):
        floor = 10 ** (-79.6 / 20)
        features = self.features(floor, active_rms=.2042)
        early_frames = features.window(START_SECONDS, START_SECONDS + .02)
        features.activations[NEW_MIDI - LOW_MIDI, early_frames] = 2. * floor
        chroma = features.chroma(START_SECONDS + .02, END_SECONDS, 24, 59)
        self.assertAlmostEqual(chroma.sum(), 1.)
        self.assertAlmostEqual(chroma[OLD_MIDI % 12] / chroma.max(), 1.)
        self.assertAlmostEqual(chroma[NEW_MIDI % 12] / chroma.max(), .2)
        self.assert_inactive(self.assess(features), floor, .2042)

    def test_quiet_sounding_bass_still_blocks_conflict(self):
        for db in (-35, -32, -30):
            with self.subTest(db=db):
                window_rms = 10 ** (db / 20)
                reference_rms = .5
                result = self.assess(self.features(window_rms, active_rms=reference_rms))
                self.assertFalse(result['valid'])
                self.assertEqual(result['conflict_interval_count'], 2)
                self.assertEqual(result['unresolved'], [])
                for row in result['changed_intervals']:
                    self.assertEqual(row['observation'], 'strong_old_weak_new_source_conflict')
                    self.assertIs(row['source_bass_active'], True)
                    self.assertAlmostEqual(row['source_bass_window_rms'], window_rms)
                    self.assertEqual(row['source_bass_reference_rms'], reference_rms)
                    self.assertAlmostEqual(row['old_bass_source_relative_support'], 1.)
                    self.assertAlmostEqual(row['new_bass_source_relative_support'], .2)
                with self.assertRaisesRegex(ValueError, '原低音独立验收未通过'):
                    require_changed_bass_source(self.candidate, result)

    def test_activity_uses_the_same_frames_as_each_chroma_window(self):
        floor = 10 ** (-79.6 / 20)
        features = self.features(floor)
        features.rms[features.window(START_SECONDS, START_SECONDS + .02)] = .1
        whole, onset = self.assess(features)['changed_intervals']
        self.assertEqual(whole['observation'], 'strong_old_weak_new_source_conflict')
        self.assertEqual(onset['observation'], 'source_bass_inactive_in_window')
        self.assertAlmostEqual(onset['source_bass_window_rms'], floor)

    def test_internal_frame_gap_cannot_use_outside_silence(self):
        features = self.features(0.)
        keep = (features.times < START_SECONDS - .05) | (features.times > END_SECONDS + .05)
        gapped = Features(features.times[keep], features.activations[:, keep], features.rms[keep],
                          features.flux[keep], features.attacks, features.source)
        self.assertGreater(gapped.times[gapped.window(START_SECONDS, END_SECONDS)][0], END_SECONDS + .01)
        result = self.assess(gapped)
        self.assertFalse(result['valid'])
        self.assertEqual([row['reason'] for row in result['unresolved']],
                         ['changed_bass_source_has_invalid_window_rms'] * 2)

    def test_relative_floor_filters_energy_above_absolute_floor(self):
        self.assert_inactive(self.assess(self.features(.003)), .003, .5)

    def test_all_song_noise_is_inactive_with_or_without_pitch_estimates(self):
        floor = 10 ** (-65 / 20)
        features = self.features(floor, active_rms=None)
        self.assert_inactive(self.assess(features), floor, floor)
        features.activations.fill(0.)
        self.assert_inactive(self.assess(features), floor, floor)

    def test_all_zero_track_still_requires_review(self):
        result = self.assess(self.features(0., active_rms=None))
        self.assertFalse(result['valid'])
        self.assertEqual({row['reason'] for row in result['unresolved']},
                         {'changed_bass_source_has_all_zero_rms'})
        for row in result['changed_intervals']:
            self.assertEqual(row['source_bass_window_rms'], 0.)
            self.assertEqual(row['source_bass_reference_rms'], 0.)
            self.assertIsNone(row['source_bass_active'])

    def test_near_zero_rms_outside_window_still_requires_review(self):
        for amplitude in (1e-12, 1e-9):
            with self.subTest(amplitude=amplitude):
                features = self.features(0., active_rms=None)
                features.rms[0] = amplitude
                result = self.assess(features)
                self.assertFalse(result['valid'])
                self.assertEqual({row['reason'] for row in result['unresolved']},
                                 {'changed_bass_source_has_all_zero_rms'})

    def test_missing_or_corrupt_features_do_not_pass_as_inactive(self):
        features = self.features(10 ** (-79.6 / 20))
        damaged_activations = features.activations.copy()
        damaged_activations[0, 0] = np.nan
        cases = [
            ('missing_features', None),
            ('missing_rms', {'rms': None}),
            ('short_rms', {'rms': features.rms[:-1]}),
            ('wrong_rms_shape', {'rms': features.rms[:, None]}),
            ('nan_rms_outside_window', {'rms': np.r_[np.nan, features.rms[1:]]}),
            ('negative_rms_outside_window', {'rms': np.r_[-.01, features.rms[1:]]}),
            ('infinite_time', {'times': np.r_[features.times[:-1], np.inf]}),
            ('out_of_order_times', {'times': features.times[::-1]}),
            ('short_activations', {'activations': features.activations[:, :-1]}),
            ('nan_activations_outside_window', {'activations': damaged_activations}),
            ('empty_window', {'window': lambda start, end: slice(0, 0)}),
            ('missing_chroma', {'chroma': None}),
            ('nan_chroma', {'chroma': lambda *args: np.full(12, np.nan)}),
            ('different_source_offset', {'source': {**self.source, 'offset_seconds': .01}}),
        ]
        for case, update in cases:
            with self.subTest(case=case):
                damaged = None if update is None else deepcopy(features)
                if damaged is not None:
                    vars(damaged).update(update)
                result = self.assess(damaged)
                self.assertFalse(result['valid'])
                self.assertTrue(result['unresolved'])
                self.assertTrue(all(row.get('observation') != 'source_bass_inactive_in_window'
                                    for row in result['changed_intervals']))

    def test_active_window_without_pitch_evidence_still_requires_review(self):
        features = self.features(.025)
        features.activations.fill(0.)
        result = self.assess(features)
        self.assertFalse(result['valid'])
        self.assertEqual({row['reason'] for row in result['unresolved']},
                         {'changed_bass_source_has_no_usable_pitch_evidence'})
        self.assertTrue(all(row['source_bass_active'] for row in result['changed_intervals']))

    def saved_assessment(self, project, version):
        assessment = assess_changed_bass_source(project, project)
        if version in (2, 3):
            assessment.update(version=version, policy={**LEGACY_POLICY_FIELDS, 'version': version})
        return json.loads(json.dumps(assessment))

    def test_saved_versions_still_pass(self):
        for version in (2, 3, 4):
            with self.subTest(version=version):
                saved = self.saved_assessment(self.baseline, version)
                self.assertEqual(saved['version'], version)
                self.assertIs(require_changed_bass_source(self.baseline, saved), saved)

    def test_passed_reports_with_inconsistent_fields_are_rejected(self):
        changes = (
            {'errors': ['new_actual_bass_conflicts_with_strong_original_bass']},
            {'unresolved': [{'reason': 'changed_bass_source_has_invalid_window_rms'}]},
            {'conflict_interval_count': 1},
            {'conflict_interval_count': False},
            {'conflict_interval_count': 0.},
        )
        for version in (2, 3, 4):
            saved = self.saved_assessment(self.baseline, version)
            for change in changes:
                with self.subTest(version=version, change=change):
                    with self.assertRaisesRegex(ValueError, '通过状态与.*记录不一致'):
                        require_changed_bass_source(self.baseline, {**saved, **change})

    def test_v2_meter_unit_restriction_is_preserved(self):
        for field in ('meter_unit_revision', 'meter_unit_correction'):
            with self.subTest(field=field):
                project = deepcopy(self.baseline)
                target = project if field == 'meter_unit_revision' else project['accepted_vocal_project']
                target[field] = {'version': 1}
                with self.assertRaisesRegex(ValueError, '规则或全曲范围不完整'):
                    require_changed_bass_source(project, self.saved_assessment(project, 2))
                require_changed_bass_source(project, self.saved_assessment(project, 3))

    def test_unknown_or_changed_versions_and_policies_are_rejected(self):
        for version in (2, 3, 4):
            saved = self.saved_assessment(self.baseline, version)
            policy = saved['policy']
            changes = (
                {'version': 99, 'policy': {**policy, 'version': 99}},
                {'version': float(version)},
                {'policy': {**policy, 'version': version + 1}},
                {'policy': {**policy, 'old_relative_support_at_least': .5}},
                {'policy': {**policy, 'bass_identity_uses_physical_grip_and_original_low_voice': 1}},
                {'policy': {**policy, 'extra': True}},
                {'policy': {key: value for key, value in policy.items() if key != 'bass_high_midi'}},
            )
            for change in changes:
                with self.subTest(version=version, change=change):
                    with self.assertRaisesRegex(ValueError, '规则或全曲范围不完整'):
                        require_changed_bass_source(self.baseline, {**saved, **change})

    def test_music_and_source_fingerprints_still_bind_all_versions(self):
        for version in (2, 3, 4):
            saved = self.saved_assessment(self.baseline, version)
            for field in ('input_music_sha256', 'source_sha256', 'source_binding_sha256'):
                with self.subTest(version=version, field=field):
                    with self.assertRaisesRegex(ValueError, '原低音独立验收已失效'):
                        require_changed_bass_source(self.baseline, {**saved, field: 'f' * 64})


if __name__ == '__main__':
    unittest.main()
