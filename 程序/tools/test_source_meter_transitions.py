"""局部两拍过渡。合成原声包含独立的整拍、首拍、分轨变化量和有序音级分布。"""
from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
from scipy.special import logit

import first_generation_meter as first
import first_generation_source as source
import source_rhythm_joint as joint
from score_export import save_json, sha256
from source_meter_bar_groups import group_fixed_pulses
from source_meter_selection import fingerprint
from source_meter_sequence import VECTOR_KEYS, sample_grid


def pulses(*, period=.86, cut=24, count=4, length=98):
    """在第 cut 个脉冲处开始短小节，两拍后恢复四拍。cut=None 表示全曲固定拍号。"""
    indices = np.arange(length)
    labels = indices % count
    if cut is not None:
        labels[cut + 2:] = (indices[cut + 2:] - 2) % count
    seconds = np.round((indices + 2.4) * period * 50) / 50
    frames = np.rint(seconds * 50).astype(int)
    bp = np.full(frames[-1] + 51, .001)
    dp = bp.copy()
    bp[frames] = .99
    dp[frames] = np.where(labels == 0, .97, .01)
    arrays = dict(beats=seconds, downbeats=seconds[labels == 0], beat_logits=logit(bp), downbeat_logits=logit(dp))
    times = np.arange(2 * len(bp)) / 100
    zeros = np.zeros_like(times)
    novelty = zeros.copy()
    novelty[2 * frames[labels == 0]] = .4
    if cut is not None:
        end = 2 * frames[cut + 2]
        novelty[end] = .099
        novelty[end + 11] = .13
    track = dict(times=times, novelty=novelty, rms=np.ones_like(times), onset_low=zeros.copy(),
                 onset_high=zeros, phrase=zeros, **{k: zeros for k in VECTOR_KEYS})
    return arrays, track, labels + 1


def group(arrays, track, version=4):
    return group_fixed_pulses(arrays['beats'], arrays, {'accompaniment': track}, version=version)


def raw_evidence(folder, arrays, track):
    path = Path(folder) / 'raw.json'
    raw = {**arrays, **{'t0_' + k: v for k, v in track.items()}}
    np.savez(path.with_suffix('.npz'), **raw)
    meta = dict(version=2, duration_seconds=float(track['times'][-1]), mix_sha256='mix',
                model_archive_sha256='model', array_sha256=sha256(path.with_suffix('.npz')), raw_only=True,
                tracks=[dict(role='accompaniment', prefix='t0', source_sha256='track')])
    save_json(path, meta)
    return path, meta, raw


def joint_inputs(folder, arrays, track, labels):
    path, meta, raw = raw_evidence(folder, arrays, track)
    beats = [dict(beat=int(label), seconds=float(t)) for label, t in zip(labels, arrays['beats'], strict=True)]
    pulse = dict(beats=beats, nominal_period_seconds=float(np.median(np.diff(arrays['beats']))))
    coverage = first._coverage(beats, arrays, first.evidence_tracks(meta, raw), meta['duration_seconds'])
    parent = dict(evidence_path=str(path), evidence_sha256=sha256(path), evidence_array_sha256=meta['array_sha256'],
                  result=dict(candidates=[dict(candidate_index=0, clock=pulse)], selected_candidate_index=0,
                              notation_level=dict(status='selected'), issues=[], coverage=coverage, mix_sha256='mix'))
    obs = dict(arrays, vocal_nuclei=np.empty((0, 2)), **{'accompaniment_' + k: v for k, v in track.items()})
    return parent, obs


class TransitionTests(unittest.TestCase):
    def test_late_soft_attack_and_tempo_bounds(self):
        for period, radius, expected in ((.86, .129, 1), (.42, .08, 0), (1.20, .15, 1)):
            with self.subTest(period=period):
                arrays, track, labels = pulses(period=period)
                result = group(arrays, track)
                self.assertFalse(result['seconds_changed'])
                np.testing.assert_array_equal([b['seconds'] for b in result['beats']], arrays['beats'])
                self.assertEqual(len(result['short_bars']), expected)
                if expected:
                    bar, = result['short_bars']
                    self.assertEqual((bar['start_index'], bar['end_index']), (24, 26))
                    self.assertTrue(bar['supported'])
                    np.testing.assert_allclose(bar['endpoint_radius_seconds'], radius)
                    self.assertAlmostEqual(bar['endpoint_novelty']['accompaniment'][1], .13)
                    np.testing.assert_array_equal([b['beat'] for b in result['beats']], labels)

    def test_independent_endpoints_and_silence(self):
        arrays, track, _ = pulses()
        end = arrays['beats'][26]
        track['novelty'][abs(track['times'] - end) < .2] = 0.
        self.assertFalse(group(arrays, track)['short_bars'])
        change = track['times'] >= end
        track['pitch_class_0'] = (~change).astype(float)
        track['pitch_class_7'] = change.astype(float)
        bar, = group(arrays, track)['short_bars']
        self.assertAlmostEqual(bar['endpoint_chroma_distance']['accompaniment'][1], 1.)
        track['pitch_class_7'] *= 0.
        self.assertFalse(group(arrays, track)['short_bars'])
        track['onset_low'][round(end * 100)] = .8
        bar, = group(arrays, track)['short_bars']
        self.assertAlmostEqual(bar['endpoint_low_onset_rise']['accompaniment'][1], .8)
        track['rms'][:] = 0.
        self.assertFalse(group(arrays, track)['short_bars'])
        track['rms'][:] = 1.
        track['onset_low'][:] = .8
        self.assertFalse(group(arrays, track)['short_bars'])

    def test_two_local_tempos_use_different_windows(self):
        from source_meter_bar_groups import _adaptive_endpoints, ADAPTIVE_CONTEXT_POLICY
        seconds = np.cumsum([.86] * 20 + [.42] * 20)
        times = np.arange(0., seconds[-1] + 1, .01)
        peaks = np.zeros_like(times)
        indices = [8, 32]
        peaks[np.rint((seconds[indices] + .11) * 100).astype(int)] = .2
        tracks = dict(bass=dict(times=times, novelty=peaks))
        _, supported, radii, _, _ = _adaptive_endpoints(seconds, tracks, ADAPTIVE_CONTEXT_POLICY)
        np.testing.assert_allclose(radii[indices], [.129, .08])
        np.testing.assert_array_equal(supported[indices], [True, False])

    def test_no_false_short_bars(self):
        for mode in ('four', 'syncopation', 'half_bar_chords', 'three'):
            with self.subTest(mode=mode):
                arrays, track, _ = pulses(cut=None, count=3 if mode == 'three' else 4)
                at = np.rint(arrays['beats'] * 100).astype(int)
                if mode == 'syncopation':
                    track['novelty'][at + 43] = 1.
                    track['onset_low'][at[2::4]] = 1.
                if mode == 'half_bar_chords':
                    track['novelty'][at[::2]] = 1.
                    change = np.searchsorted(arrays['beats'][::2], track['times'], side='right') % 2
                    track['pitch_class_0'] = change
                    track['pitch_class_7'] = 1 - change
                    arrays['downbeat_logits'][at[2::4] // 2] = logit(.85)
                self.assertFalse(group(arrays, track)['short_bars'])

    def test_context_and_both_model_endpoints_required(self):
        for cut, length in ((8, 74), (60, 70)):
            arrays, track, _ = pulses(cut=cut, length=length)
            self.assertFalse(group(arrays, track)['short_bars'])
        for weak in (24, 26):
            arrays, track, _ = pulses()
            arrays['downbeat_logits'][round(arrays['beats'][weak] * 50)] = logit(.64)
            self.assertFalse(group(arrays, track)['short_bars'])

    def test_adjacent_transitions_need_three_complete_bars_between_them(self):
        for gap in (8, 12, 16):
            with self.subTest(gap=gap):
                arrays, track, labels = pulses()
                second = 26 + gap
                labels[second + 2:] = np.arange(len(labels) - second - 2) % 4 + 1
                frames = np.rint(arrays['beats'] * 50).astype(int)
                arrays['downbeat_logits'][frames] = logit(np.where(labels == 1, .97, .01))
                arrays['downbeats'] = arrays['beats'][labels == 1]
                track['novelty'][frames[labels == 1] * 2] = .4
                result = group(arrays, track)
                expected = [24, second] if gap >= 12 else []
                self.assertEqual([bar['start_index'] for bar in result['short_bars']], expected)
                if expected:
                    np.testing.assert_array_equal([b['beat'] for b in result['beats']], labels)

    def test_half_beat_grid_restarts_after_every_short_bar(self):
        labels = [3, 4, 1, 2, 1, 2, 3, 4, 1, 2, 1, 2, 3]
        beats = [dict(seconds=i * .75, beat=k) for i, k in enumerate(labels)]
        for divisions in (2, 3, 4):
            for phase in (0, 1, 2):
                at, positions = sample_grid(beats, phase, {}, 0, 20, divisions)
                expected = [((k - 1 + phase) % 4) * divisions + j for k in labels[:-1] for j in range(divisions)]
                np.testing.assert_array_equal(positions, expected)
                old_at, legacy = sample_grid(beats, phase, {}, 0, 20, divisions, legacy_grid=True)
                np.testing.assert_array_equal(old_at, at)
                self.assertNotEqual(legacy[4 * divisions], positions[4 * divisions])
        for count in (3, 4):
            regular = [dict(seconds=i * .75, beat=(i + 1) % count + 1) for i in range(50)]
            for phase in range(count):
                args = (regular, phase, {}, .25, 30, 2, count)
                np.testing.assert_array_equal(sample_grid(*args), sample_grid(*args, legacy_grid=True))


class JointTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.arrays, self.track, self.labels = pulses()

    def decide(self, labels):
        parent, obs = joint_inputs(self.folder, self.arrays, self.track, labels)
        old = deepcopy(parent)
        result = joint.decide_joint(parent, obs)
        self.assertEqual(parent, old)
        self.assertEqual(result['selected_meter'], [4, 4])
        return result

    def test_repair_conflicting_window_and_keep_qualified_clock(self):
        for upstream in (self.labels, (np.arange(len(self.labels)) + 2) % 4 + 1):
            result = self.decide(upstream)
            self.assertEqual(result['joint_rhythm']['policy'], joint.POLICY_V6)
            self.assertEqual('regrouping' in result['joint_rhythm'], upstream is not self.labels)
            self.assertNotIn('local_joint_bar_phase_needs_review', [i['kind'] for i in result['issues']])
            beats = result['effective_source_clock']['beats']
            np.testing.assert_array_equal([b['beat'] for b in beats], self.labels)
            np.testing.assert_array_equal([b['seconds'] for b in beats], self.arrays['beats'])
            clock = source.make_source_clock(result, allow_review=True, include_review_head=True)
            bars = clock['measure_timeline']
            bar, = result['bar_first_beat']['local_short_bars']
            self.assertEqual((bar['start_index'], bar['end_index']), (24, 26))
            self.assertEqual([b['meter'] for b in bars if b['meter'] != [4, 4]], [[2, 4]])
            self.assertEqual([b['end_tick'] - b['start_tick'] for b in bars if b['pickup']], [960])
            self.assertEqual(clock['audio_origin_seconds'], 0.)

    def test_no_global_rotation_even_when_models_prefer_opposite_phase(self):
        forced = (self.labels + 1) % 4 + 1
        steps = np.rint(self.arrays['beats'] * 50).astype(int)
        self.arrays['downbeat_logits'][steps] = logit(np.where(forced == 1, .97, .01))
        self.arrays['downbeats'] = self.arrays['beats'][forced == 1]
        self.track['novelty'][steps[forced == 1] * 2] = 1.
        result = self.decide(self.labels)
        info = result['joint_rhythm']
        self.assertEqual(np.argmax(info['candidates'][0]['phase_scores']), 2)
        self.assertEqual(info['chosen_rotation'], 0)
        self.assertIn('local_joint_bar_phase_needs_review', [i['kind'] for i in result['issues']])
        clock = source.make_source_clock(result, allow_review=True, include_review_head=True)
        self.assertTrue(all(b['end_tick'] - b['start_tick'] in (960, 1920) for b in clock['measure_timeline']))

    def test_conflict_without_endpoint_keeps_review(self):
        self.track['novelty'][abs(self.track['times'] - self.arrays['beats'][26]) < .2] = 0.
        result = self.decide((np.arange(len(self.labels)) + 2) % 4 + 1)
        self.assertNotIn('regrouping', result['joint_rhythm'])
        self.assertIn('local_joint_bar_phase_needs_review', [i['kind'] for i in result['issues']])

    def test_regular_three_and_four_reach_timeline_without_short_bars(self):
        for count in (3, 4):
            arrays, track, _ = pulses(cut=None, count=count, length=122)
            beats = group(arrays, track)['beats']
            parent, obs = joint_inputs(self.folder, arrays, track, [b['beat'] for b in beats])
            result = joint.decide_joint(parent, obs)
            self.assertEqual(result['selected_meter'], [count, 4])
            clock = source.make_source_clock(result, allow_review=True, include_review_head=True)
            self.assertTrue(all(b['meter'] == [count, 4] for b in clock['measure_timeline']))


class ReplayTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.arrays, self.track, self.labels = pulses(length=122)

    def test_worker_reuses_decisions_only_when_resuming(self):
        with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1] / 'desktop'), *sys.path]):
            from worker import saved_joint_decision
        resume = dict(reuse_same_task_observations=True)
        root = self.folder / 'arrangement/first_source_meter'
        self.assertIsNone(saved_joint_decision(resume, self.folder))
        for parent in (root, root / 'source_resolution', root / 'source_content'):
            path = parent / 'joint_rhythm/decision.json'
            save_json(path, {})
            self.assertEqual(saved_joint_decision(resume, self.folder), path)
            self.assertIsNone(saved_joint_decision({}, self.folder))
        explicit = self.folder / 'saved.json'
        save_json(explicit, {})
        self.assertEqual(saved_joint_decision(dict(resume, first_source_decision=explicit), self.folder), explicit)

    def test_legacy_grouping_versions(self):
        # 分别锁定旧策略的完整字段和旧窗口漏掉缓起音时的输出。
        digests = ('d5fa0fe847dbf6d6793420c13b8a879fc980b95d6e4457ed7d12e06698c577ac',
                   'a16dbaa913d39f3d4504a6413d63f5e72e3b4f0de28d36355741071fa917c51b',
                   'f894afd734072cec465ea0bdda1812ff0af3c84e89af12aac330b07632ee8920')
        for version, digest in enumerate(digests, 1):
            with self.subTest(version=version):
                result = group(self.arrays, self.track, version)
                self.assertEqual(fingerprint(result['policy']), digest)
                self.assertEqual(result['short_bars'], [])
                self.assertEqual([i['kind'] for i in result['issues']], ['fixed_grid_phase_conflict'])
                self.assertEqual([b['beat'] for b in result['beats']], [3, 4, 1, 2] * 30 + [3, 4])
        # 端点概率介于两代阈值之间时，旧版分别走不同的分支。
        end = self.arrays['beats'][26]
        self.track['novelty'][round(end * 100)] = .4
        self.arrays['downbeat_logits'][round(end * 50)] = logit(.75)
        self.assertEqual([len(group(self.arrays, self.track, v)['short_bars']) for v in (1, 2, 3)], [0, 1, 1])

    def test_legacy_joint_versions(self):
        digests = ('96aedba23c77972a66e0f1e8a5bfce9a6733687fb92dcab1cae60844adcae0cd',
                   'f054203b03f007af814f65146c83b7d8ddd085613f0e7848a2124b30e89cf118',
                   '2dd8068ba1a60a8b61a17427afdc3f478074e30c4109dec352adff343a17dfb3',
                   'c919c039fa183510aa58192b6184a80952e8ce9a81b560640269d41a74c4d4df',
                   '5410e17ede81a13c4487da87d3673130fe7aff3adec923c39771c556ab209bec')
        labels = (np.arange(len(self.labels)) + 2) % 4 + 1
        parent, obs = joint_inputs(self.folder, self.arrays, self.track, labels)
        for version, digest in enumerate(digests, 1):
            with self.subTest(version=version):
                policy = getattr(joint, 'POLICY_V' + str(version))
                result = joint.decide_joint(parent, obs, policy=policy)
                info = result['joint_rhythm']
                self.assertEqual(fingerprint(info['policy']), digest)
                self.assertEqual(info['chosen_rotation'], 0)
                self.assertEqual('unit_grid_evidence' in info['candidates'][0], version >= 2)
                self.assertEqual(result['effective_source_clock'], parent['result']['candidates'][0]['clock'])
                self.assertEqual(result.get('meter_hypotheses', {}).get('policy', {}).get('version'),
                                 (None, None, 1, 2, 2)[version - 1])
                issue, = result['bar_first_beat']['issues']
                self.assertEqual((issue['kind'], issue['best_local_rotation']),
                                 ('local_joint_bar_phase_needs_review', 2))
        with self.assertRaises(ValueError):
            joint.decide_joint(parent, obs, policy=dict(joint.POLICY_V5, grouping_version=4))

    def test_explicit_unit_version_uses_chroma_only_for_v4(self):
        import soundfile as sf
        from meter_unit_entry import inspect_unit_decision
        from source_meter_selection import select_meter
        end = self.arrays['beats'][26]
        change = self.track['times'] >= end
        self.track['novelty'][abs(self.track['times'] - end) < .2] = 0.
        self.track['pitch_class_0'] = (~change).astype(float)
        self.track['pitch_class_7'] = change.astype(float)
        path, meta, raw = raw_evidence(self.folder, self.arrays, self.track)
        audio = self.folder / 'mix.wav'
        sf.write(audio, np.zeros(round(meta['duration_seconds'] * 8000)), 8000)
        meta['mix_sha256'] = sha256(audio)
        save_json(path, meta)
        selection = self.folder / 'selection.json'
        save_json(selection, select_meter(meta, raw))
        knots = [dict(quarter=i, seconds=float(t)) for i, t in enumerate(self.arrays['beats'])]
        binding = dict(sources=dict(mix=dict(path=str(audio), sha256=meta['mix_sha256'])))
        project = dict(accepted_vocal_project=dict(timing=dict(knots=knots)),
                       shared_analysis=dict(input_binding=binding))
        for version, count in ((3, 0), (4, 1)):
            result = inspect_unit_decision(project, path, selection, 1., grouping_version=version)
            self.assertEqual(len(result['fixed_pulse_grouping']['short_bars']), count)

    def test_new_and_stored_first_policies_through_all_parent_versions(self):
        import soundfile as sf
        from first_generation_tail import build_tail_decision
        from first_generation_resolution import build_resolution
        from first_generation_content import build_content

        path, meta, raw = raw_evidence(self.folder, self.arrays, self.track)
        # 静音文件只用来验证来源、时长和补证重放。清楚的拍点和缓起音由合成模型提供。
        audio = self.folder / 'mix.wav'
        meta['duration_seconds'] += 5
        sf.write(audio, np.zeros(round(meta['duration_seconds'] * 8000)), 8000)
        track = dict(path=str(audio), sha256=sha256(audio))
        meta['mix_sha256'] = meta['tracks'][0]['source_sha256'] = track['sha256']
        save_json(path, meta)
        voice = self.folder / 'voice.json'
        save_json(voice, {})
        binding = dict(vocal_project=str(voice), vocal_project_sha256=sha256(voice),
                       sources=dict(mix=track, accompaniment=track, drums=track),
                       duration_seconds=meta['duration_seconds'])
        self.assertEqual(fingerprint(first.POLICY), '369aa65f295135722cb5997d7a8344391a3a02fa976ea511a5122609b097de09')
        for policy, grouping_version in ((first.POLICY, 3), (None, 4)):
            with self.subTest(grouping_version=grouping_version):
                decision = first.decide_first_generation(meta, raw, policy=policy)
                self.assertEqual(decision['policy']['grouping_version'], grouping_version)
                self.assertTrue(all(c['grouping']['version'] == grouping_version for c in decision['candidates']))
                self.assertEqual(len(decision['bar_first_beat']['local_short_bars']), int(grouping_version == 4))
                initial = self.folder / 'initial.json'
                save_json(initial, source._bound_decision(decision, path, binding))
                tail = self.folder / 'tail.json'
                save_json(tail, build_tail_decision(initial, binding, []))
                resolution = self.folder / 'resolution.json'
                save_json(resolution, build_resolution(initial, binding, []))
                content = self.folder / 'content.json'
                save_json(content, build_content(resolution, binding))
                for version, file in enumerate((initial, tail, resolution, content), 1):
                    bound = joint.replay_parent(file, binding)
                    self.assertEqual(bound['version'], version)
                    self.assertEqual(bound['result']['candidates'], decision['candidates'])
                    with self.assertRaises(source.UnresolvedFirstSource) as error:
                        source.load_first_decision(file, binding)
                    self.assertEqual(error.exception.decision, bound['result'])
                # 单独保存与重放外层 v5。只使用混音模型，避开对额外分轨推理环境的依赖。
                no_drums = dict(binding, sources=dict(mix=track, accompaniment=track))
                parent = source._bound_decision(decision, path, no_drums)
                save_json(initial, parent)
                folder = self.folder / str(grouping_version)
                _, observations = joint.prepare_observations(no_drums, parent, folder)
                policy = joint.POLICY_V5 if grouping_version == 3 else joint.POLICY_V6
                selected = joint.decide_joint(parent, observations, policy=policy)
                bound = joint.make_joint_bound(initial, parent, folder / 'observations.json', selected)
                file = folder / 'decision.json'
                save_json(file, bound)
                self.assertEqual(source.load_first_decision(file, no_drums, allow_review=True), bound)
        invalid = deepcopy(decision)
        invalid['policy']['grouping_version'] = 3
        invalid['policy_sha256'] = fingerprint(invalid['policy'])
        save_json(initial, source._bound_decision(invalid, path, binding))
        with self.assertRaises(ValueError):
            joint.replay_parent(initial, binding)

