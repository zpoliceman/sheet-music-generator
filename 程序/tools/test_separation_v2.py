"""Exercise the separation contracts on Windows without CUDA or model files."""
from contextlib import nullcontext, redirect_stderr, redirect_stdout
import copy
from hashlib import sha256
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import numpy as np
import soundfile as sf

import accompaniment_sources
import check_environment
from generation_contracts import GenerationConflict, check_separation, digest
import platform_runtime
import roformer_separate as roformer
import separation_v2 as v2

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / '程序/desktop'))
import worker

SR = roformer.TARGET_SR


def tone(frames=256, peak=1.4):
    left = np.sin(np.arange(frames) * (np.pi / 16)).astype(np.float32) * np.float32(peak)
    return np.column_stack((left, -left * np.float32(.5)))


class Tensor:
    """Small array stand-in for the tensor operations used at the model boundary."""
    def __init__(self, array):
        self.array = array

    def __getitem__(self, index):
        return Tensor(self.array[index])

    def __truediv__(self, scale):
        return Tensor(self.array / scale)

    def cpu(self):
        return self

    def numpy(self):
        return self.array


class OfflineFixture(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(TemporaryDirectory(dir=Path.cwd()))
        self.root = Path(temp).resolve()
        self.python = self.root / 'roformer-python.exe'
        self.python.touch()
        self.model_dir = self.root / 'roformer'
        self.model_dir.mkdir()
        self.ckpt = self.model_dir / roformer.ROFORMER_CKPT_NAME
        self.config = self.model_dir / roformer.ROFORMER_YAML_NAME
        for path, constant in ((self.ckpt, 'ROFORMER_CKPT_SHA256'), (self.config, 'ROFORMER_YAML_SHA256')):
            path.write_bytes(path.name.encode())
            self.enterContext(patch.object(roformer, constant, digest(path)))
        self.network = self.enterContext(patch.object(socket.socket, 'connect',
                                                       side_effect=AssertionError('network call')))
        self.output = self.root / 'separated'
        self.mix_path = self.root / 'mix.wav'
        self.mix = tone()
        sf.write(self.mix_path, self.mix, SR, subtype='FLOAT')

    def tearDown(self):
        self.network.assert_not_called()

    def fake_torch(self):
        backend = SimpleNamespace(from_numpy=Tensor, manual_seed=Mock(), inference_mode=nullcontext,
                                  cuda=Mock(is_available=Mock(return_value=True),
                                            max_memory_allocated=Mock(return_value=1234)))
        self.enterContext(patch.dict(sys.modules, torch=backend))
        return backend

    def fake_separator(self, *, silent_vocals=False):
        def demix(*, mix, override_model_segment_size):
            vocals = mix * np.float32(0 if silent_vocals else .25)
            return {'InSTruMENTal': mix - vocals, 'Vocals': vocals}

        model = SimpleNamespace(primary_stem_name='Instrumental', secondary_stem_name='Vocals',
                                _use_model_segment_override=Mock(return_value=True), demix=Mock(side_effect=demix))
        sep = SimpleNamespace(use_autocast=False, model_instance=model)

        def load(*, model_filename):
            self.assertEqual(model_filename, roformer.ROFORMER_CKPT_NAME)
            self.assertEqual(sep.download_model_files(model_filename), (
                roformer.ROFORMER_CKPT_NAME, 'MDXC', 'melband_roformer_instvox_duality_v2',
                str(self.ckpt), str(self.config)))

        sep.load_model = Mock(side_effect=load)
        sep.download_model_files = Mock(side_effect=AssertionError('online model discovery'))
        return Mock(return_value=sep), model

    def fake_demucs(self):
        remote = self.root / 'remote'
        remote.mkdir()
        contents = b'Demucs model fixture'
        prefix = sha256(contents).hexdigest()[:8]
        filename = f'955717e8-{prefix}.th'
        (remote / 'htdemucs.yaml').write_text('{"models": ["955717e8"]}', encoding='utf-8')
        self.weight = self.root / '.cache/torch/hub/checkpoints' / filename
        self.weight.parent.mkdir(parents=True)
        self.weight.write_bytes(contents)
        model = SimpleNamespace(sources=['drums', 'bass', 'other', 'vocals'], samplerate=SR, audio_channels=2)
        model.eval = Mock(return_value=model)

        def apply(loaded, wave, **settings):
            self.assertIs(loaded, model)
            self.assertEqual(settings, dict(device='cuda', shifts=1, split=True, overlap=.25,
                                            segment=7, progress=True))
            return Tensor(np.stack([wave.numpy() * f for f in (.37, -.11, .42, .32)], axis=1))

        self.apply_demucs = Mock(side_effect=apply)
        self.load_demucs = Mock(return_value=model)
        self.online_demucs = Mock(side_effect=AssertionError('online Demucs loading'))
        self.enterContext(patch.object(v2, 'ROOT', self.root))
        self.enterContext(patch.dict(sys.modules, {
            'yaml': SimpleNamespace(safe_load=json.loads),
            'demucs': SimpleNamespace(),
            'demucs.pretrained': SimpleNamespace(REMOTE_ROOT=remote,
                _parse_remote_files=lambda _: {'955717e8': 'https://dl.fbaipublicfiles.com/demucs/' + filename},
                get_model=self.online_demucs),
            'demucs.states': SimpleNamespace(load_model=self.load_demucs),
            'demucs.apply': SimpleNamespace(apply_model=self.apply_demucs,
                                            BagOfModels=lambda models, *_: models[0]),
        }))
        return model

    def run_v2(self, **kwargs):
        return v2.separate_roformer_htdemucs_v2(
            self.mix_path, self.output, roformer_python=self.python, model_dir=self.model_dir, **kwargs)

    def run_v2_with_models(self, *, silent_vocals=False):
        self.fake_torch()
        self.fake_demucs()
        factory, _model = self.fake_separator(silent_vocals=silent_vocals)
        self.stage_one_hashes = {}

        def run(audio, output, python, model_dir, check_cancel, allow_silent_stem):
            self.assertEqual(python, self.python)
            sidecar = roformer.separate(audio, output, model_dir, separator_factory=factory,
                                        allow_silent_stem=allow_silent_stem)
            self.stage_one_hashes.update({role: digest(output / f'{role}.wav') for role in sidecar['stems']})
            (output / 'roformer.json').write_text(json.dumps(sidecar, allow_nan=False), encoding='utf-8')
            return sidecar

        with (patch.object(v2, 'run_roformer', side_effect=run),
              patch.object(roformer.metadata, 'version', return_value=roformer.REQUIRED_ROTARY_VERSION)):
            return self.run_v2(allow_silent_stem=silent_vocals)


class OfflinePreflight(OfflineFixture):
    def test_runtime_expands_defaults_and_overrides(self):
        home = Path.home()
        with patch.dict(os.environ):
            os.environ.pop('SMG_ROFORMER_PYTHON', None)
            os.environ.pop('SMG_ROFORMER_MODEL_DIR', None)
            py, models = platform_runtime.roformer_paths()
            executable = 'python.exe' if os.name == 'nt' else 'bin/python'
            self.assertEqual(py, home / '.conda/envs/roformer' / executable)
            self.assertEqual(models, home / '.roformer_checkpoints')
            with patch.dict(os.environ, SMG_ROFORMER_PYTHON='~/my-runner',
                            SMG_ROFORMER_MODEL_DIR='relative-models'):
                self.assertEqual(platform_runtime.roformer_paths(),
                                 (home / 'my-runner', Path.cwd() / 'relative-models'))

    def test_missing_python_fails_before_model_verification(self):
        self.python.unlink()
        with patch.object(roformer, 'verify_roformer_model_files') as verify, patch.object(v2.subprocess, 'Popen') as spawn:
            with self.assertRaisesRegex(FileNotFoundError, 'SMG_ROFORMER_PYTHON'):
                self.run_v2()
            verify.assert_not_called()
            spawn.assert_not_called()

    def test_missing_or_corrupt_roformer_files_fail_before_launch(self):
        with patch.object(v2.subprocess, 'Popen') as spawn, patch.object(v2, 'verify_demucs_weights') as demucs:
            for path in (self.ckpt, self.config):
                with self.subTest(path=path.name):
                    original = path.read_bytes()
                    path.unlink()
                    with self.assertRaisesRegex(FileNotFoundError, path.name):
                        self.run_v2()
                    path.write_bytes(b'wrong SHA-256')
                    with self.assertRaisesRegex(ValueError, 'SHA-256'):
                        self.run_v2()
                    path.write_bytes(original)
            spawn.assert_not_called()
            demucs.assert_not_called()

    def test_roformer_interpreter_verifies_its_own_weights(self):
        self.config.write_bytes(b'wrong')
        with patch.object(roformer.metadata, 'version', return_value='0.6.5'):
            factory = Mock()
            with self.assertRaisesRegex(ValueError, 'SHA-256'):
                roformer.separate(self.mix_path, self.output, self.model_dir, separator_factory=factory)
            factory.assert_not_called()

    def test_rotary_092_and_missing_package_fail_before_model_load(self):
        factory = Mock()
        with patch.object(roformer.metadata, 'version', return_value='0.9.2'):
            with self.assertRaisesRegex(RuntimeError, r'0\.6\.5.*0\.9\.2'):
                roformer.separate(self.mix_path, self.output, self.model_dir, separator_factory=factory)
        with patch.object(roformer.metadata, 'version', side_effect=roformer.metadata.PackageNotFoundError):
            with self.assertRaisesRegex(RuntimeError, '缺少 rotary-embedding-torch'):
                roformer.separate(self.mix_path, self.output, self.model_dir, separator_factory=factory)
        factory.assert_not_called()

    def test_production_path_requires_cuda_and_forbids_autocast(self):
        backend = self.fake_torch()
        factory, model = self.fake_separator()
        with patch.object(roformer.metadata, 'version', return_value='0.6.5'):
            backend.cuda.is_available.return_value = False
            with self.assertRaisesRegex(RuntimeError, '需要 CUDA'):
                roformer.separate(self.mix_path, self.output, self.model_dir, separator_factory=factory)
            factory.assert_not_called()
            backend.cuda.is_available.return_value = True
            factory.return_value.use_autocast = True
            with self.assertRaisesRegex(RuntimeError, 'autocast'):
                roformer.separate(self.mix_path, self.output, self.model_dir, separator_factory=factory)
            model.demix.assert_not_called()

    def test_demucs_missing_and_bad_checksum_fail_before_roformer_launch(self):
        self.fake_demucs()
        with patch.object(v2.subprocess, 'Popen') as spawn:
            self.weight.unlink()
            with self.assertRaisesRegex(FileNotFoundError, 'Demucs 离线缓存'):
                self.run_v2()
            self.weight.write_bytes(b'corrupt cached model')
            with self.assertRaisesRegex(ValueError, 'Demucs.*SHA-256'):
                self.run_v2()
            spawn.assert_not_called()
        self.load_demucs.assert_not_called()
        self.online_demucs.assert_not_called()


class RoformerAudio(OfflineFixture):
    def test_uniform_gain_round_trip_keeps_loud_float_stems(self):
        backend = self.fake_torch()
        factory, model = self.fake_separator()
        with patch.object(roformer.metadata, 'version', return_value='0.6.5'):
            report = roformer.separate(self.mix_path, self.output, self.model_dir, separator_factory=factory)
        kwargs = factory.call_args.kwargs
        self.assertEqual([kwargs[key] for key in ('use_autocast', 'use_soundfile', 'sample_rate', 'log_level')],
                         [False, True, SR, 40])
        model._use_model_segment_override.assert_called_once_with(len(self.mix) / SR)
        inference = model.demix.call_args.kwargs
        self.assertTrue(inference['override_model_segment_size'])
        np.testing.assert_array_equal(inference['mix'], (self.mix / report['gain_scale']).T)
        self.assertEqual(inference['mix'].dtype, np.float32)
        self.assertAlmostEqual(float(np.abs(inference['mix']).max()), .85, places=6)
        for role, scale in (('vocals', .25), ('accompaniment', .75)):
            restored, info = roformer.read_float_stem(self.output / f'{role}.wav', len(self.mix))
            np.testing.assert_allclose(restored, (self.mix * scale).astype(np.float32), atol=2e-7, rtol=0)
            self.assertEqual(info['subtype'], 'FLOAT')
        restored, _ = sf.read(self.output / 'accompaniment.wav', dtype='float32')
        self.assertGreater(np.max(np.abs(restored)), 1.0)
        self.assertLess(abs(report['gain_error_db']), .01)
        self.assertLess(report['residual_db'], -60)
        backend.manual_seed.assert_called_once_with(roformer.SEED)

    def test_resamples_48khz_mono_and_preserves_antiphase_stereo(self):
        self.fake_torch()

        def resample(wave, before, after):
            self.assertEqual((before, after), (48000, SR))
            data = wave.numpy()
            self.assertEqual(data.shape, (1, 48001))
            indices = np.arange(44101) * before // after
            return Tensor(data[:, indices])

        resampler = Mock(side_effect=resample)
        with patch.dict(sys.modules, {'torchaudio.functional': SimpleNamespace(resample=resampler)}):
            sf.write(self.mix_path, tone(48001)[:, 0], 48000, subtype='FLOAT')
            stereo, original = roformer.standardize_audio(self.mix_path)
        self.assertEqual((original['samplerate'], original['channels']), (48000, 1))
        self.assertEqual(stereo.shape, (44101, 2))
        np.testing.assert_array_equal(stereo[:, 0], stereo[:, 1])
        resampler.assert_called_once()
        antiphase = tone()
        antiphase[:, 1] = -antiphase[:, 0]
        sf.write(self.mix_path, antiphase, SR, subtype='FLOAT')
        standardized, _ = roformer.standardize_audio(self.mix_path)
        np.testing.assert_array_equal(standardized, antiphase)
        self.assertGreater(roformer.stereo_rms(standardized), 0)

    def test_resampling_matches_exact_length_for_long_48khz_inputs(self):
        self.fake_torch()
        for frames,expected,delta in ((2_880_011,2_646_011,-1), (8_640_010,7_938_010,-1),
                                      (2_880_011,2_646_011,1), (2_880_011,2_646_011,-2),
                                      (2_880_011,2_646_011,2)):
            with self.subTest(frames=frames,resampler_error=delta):
                self.assertEqual(roformer.standardized_frame_count(frames,48000),expected)
                raw = np.ones((frames,1),dtype=np.float32)
                sampled = np.ones((1,expected+delta),dtype=np.float32)
                sampled[:,-1] = 2
                backend = SimpleNamespace(resample=Mock(return_value=Tensor(sampled)))
                with (patch.dict(sys.modules,{'torchaudio.functional':backend}),
                      patch.object(sf,'read',return_value=(raw,48000)), patch.object(sf,'info'),
                      patch.object(roformer,'audio_info',return_value={'frames':frames})):
                    if abs(delta)>1:
                        with self.assertRaisesRegex(ValueError,'重采样得到'):
                            roformer.standardize_audio(self.mix_path)
                    else:
                        stereo,original = roformer.standardize_audio(self.mix_path)
                        self.assertEqual(stereo.shape,(expected,2))
                        self.assertEqual(original['frames'],frames)
                        np.testing.assert_array_equal(stereo[-1],[2 if delta<0 else 1]*2)

    def test_rejects_unsupported_channels_silent_and_nonfinite_input(self):
        for wave, message in ((np.zeros((20, 3)), '声道'), (np.zeros((20, 2)), '静音'),
                              (np.full((20, 2), np.nan), '非有限值')):
            with self.subTest(message=message):
                sf.write(self.mix_path, wave, SR, subtype='FLOAT')
                with self.assertRaisesRegex(ValueError, message):
                    roformer.standardize_audio(self.mix_path)

    def test_rejects_invalid_shape_identical_stems_and_ambiguous_labels(self):
        mix = self.mix
        for vocals, accompaniment, message in (
                (mix[:-1], mix, '帧数'), (mix[:, :1], mix, '声道'),
                (np.full_like(mix, np.inf), mix, '非有限值'), (.5 * mix, .5 * mix, '相同'),
                (np.zeros_like(mix), np.zeros_like(mix), '均接近静音')):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                roformer.validate_roformer_outputs(mix, vocals, accompaniment)
        model = SimpleNamespace(primary_stem_name='Instrumental', secondary_stem_name='Vocals')
        main = roformer.roformer_stem_keys({'OTHER': mix, 'Instrumental': mix, 'vOcAlS': mix}, model)
        self.assertEqual(main, {'vocals': 'vOcAlS', 'accompaniment': 'Instrumental'})
        self.assertEqual(roformer.roformer_stem_keys({'Other': mix, 'Vocals': mix}, model)['accompaniment'], 'Other')
        for stems in ({'Vocals': mix}, {'Vocals': mix, 'VOCALS': mix, 'Instrumental': mix},
                      {'primary': mix, 'secondary': mix}):
            with self.assertRaisesRegex(ValueError, '唯一'):
                roformer.roformer_stem_keys(stems, model)

    def test_gain_and_residual_fail_independently_and_per_channel(self):
        mix = self.mix
        self.assertAlmostEqual(roformer.rms_db(.1 * mix) - roformer.rms_db(mix), -20, places=5)
        with self.assertRaisesRegex(ValueError, '增益偏差 -0.915'):
            roformer.validate_roformer_outputs(mix, .2 * mix, .7 * mix)
        with self.assertRaisesRegex(ValueError, '残差'):
            roformer.validate_roformer_outputs(mix, -.25 * mix, -.75 * mix)
        mixed = mix[:, ::-1].copy()
        accompaniment = mixed * .75
        accompaniment[:, 0] -= mixed[:, 0] * .1
        with self.assertRaisesRegex(ValueError, 'L 重建'):
            roformer.validate_roformer_outputs(mixed, .25 * mixed, accompaniment)
        mixed[:, 1] = 0
        result = roformer.validate_roformer_outputs(mixed, .25 * mixed, .75 * mixed)
        self.assertFalse(result['per_channel']['R']['checked'])

    def test_zero_mask_guard_uses_the_whole_track_and_allows_single_stems(self):
        mix = self.mix
        with self.assertRaisesRegex(ValueError, '55 dB'):
            roformer.validate_roformer_outputs(mix, mix * .0001, mix)
        instrument_only = roformer.validate_roformer_outputs(mix, np.zeros_like(mix), mix,
                                                             allow_silent_stem=True)
        self.assertAlmostEqual(instrument_only['gain_error_db'], 0)
        self.assertEqual(roformer.validate_roformer_outputs(mix, mix, np.zeros_like(mix))['gain_error_db'], 0)
        vocals = mix * .25
        vocals[:len(mix) // 2] = 0
        roformer.validate_roformer_outputs(mix, vocals, mix - vocals)

    def test_reads_written_stems_and_rejects_wrong_encoding_or_nan(self):
        path = self.root / 'bad.wav'
        for wave, rate, subtype, message in (
                (self.mix, SR, 'PCM_16', 'FLOAT WAV'), (self.mix, 48000, 'FLOAT', 'FLOAT WAV'),
                (self.mix[:-1], SR, 'FLOAT', 'FLOAT WAV'), (self.mix[:, 0], SR, 'FLOAT', 'FLOAT WAV'),
                (np.full_like(self.mix, np.nan), SR, 'FLOAT', '数值无效')):
            with self.subTest(rate=rate, subtype=subtype, shape=wave.shape):
                sf.write(path, wave, rate, subtype=subtype)
                with self.assertRaisesRegex(ValueError, message):
                    roformer.read_float_stem(path, len(self.mix))

    def test_cli_passes_allow_silent_stem_and_saves_metrics_as_json(self):
        self.fake_torch()
        factory, _ = self.fake_separator(silent_vocals=True)
        report = self.root / 'roformer.json'
        with (patch.dict(sys.modules, {'audio_separator.separator': SimpleNamespace(Separator=factory)}),
              patch.object(roformer.metadata, 'version', return_value='0.6.5')):
            result = roformer.main(['--audio', str(self.mix_path), '--output-dir', str(self.output),
                                    '--model-dir', str(self.model_dir), '--report', str(report),
                                    '--allow-silent-stem'])
        self.assertEqual(result, 0)
        self.assertLess(worker.read(report)['vocals_rms_db'], -100)
        self.assertEqual(worker.read(report)['packages']['rotary-embedding-torch'], '0.6.5')


class SubsplitAndContracts(OfflineFixture):
    def write_report(self, result):
        path = self.root / 'demucs.json'
        worker.write(path, {'checks': {'demucs_short_inference': dict(result, status='passed')}})
        return path

    def test_subsplit_demixes_only_accompaniment_and_conserves_float32(self):
        self.mix[:, 1] = -self.mix[:, 0]
        sf.write(self.mix_path, self.mix, SR, subtype='FLOAT')
        result = self.run_v2_with_models()
        self.assertEqual(result['separation_policy'], v2.POLICY_V2)
        self.assertEqual(result['input_sha256'], digest(self.mix_path))
        self.assertEqual(result['random_shift_seed'], roformer.SEED)
        self.assertEqual(result['subsplit']['demucs_weights'][0]['sha256'], digest(self.weight))
        self.load_demucs.assert_called_once_with(self.weight)
        self.online_demucs.assert_not_called()
        self.assertLess(result['subsplit']['max_conservation_error'], 1e-4)
        self.assertEqual(set(result['outputs']), set(v2.STEM_ROLES))
        for role, expected in self.stage_one_hashes.items():
            self.assertEqual(digest(result['outputs'][role]), expected)
        stems = {role: roformer.read_float_stem(path, len(self.mix))[0]
                 for role, path in result['outputs'].items()}
        accompaniment, drums, bass = (stems[role] for role in ('accompaniment', 'drums', 'bass'))
        model_input = self.apply_demucs.call_args.args[1].numpy()[0].T
        np.testing.assert_array_equal(model_input, accompaniment / roformer.stereo_rms(accompaniment))
        np.testing.assert_array_equal(stems['other'], (accompaniment - drums) - bass)
        np.testing.assert_allclose(((drums + bass) + stems['other']), accompaniment, atol=1e-4, rtol=0)
        self.assertTrue(check_separation(self.write_report(result), self.mix_path)['valid'])

    def test_acapella_with_zero_accompaniment_skips_demucs_forward(self):
        self.fake_torch()
        model = self.fake_demucs()
        drums, bass, metrics = v2.split_accompaniment(model, np.zeros_like(self.mix))
        self.assertFalse(drums.any())
        self.assertFalse(bass.any())
        self.assertTrue(metrics['silent_accompaniment'])
        self.apply_demucs.assert_not_called()

    def test_failed_subsplit_leaves_existing_stems_intact(self):
        self.output.mkdir()
        old = self.output / 'vocals.wav'
        sf.write(old, self.mix, SR, subtype='FLOAT')
        expected = digest(old)
        with patch.object(v2, 'split_accompaniment', side_effect=ValueError('invalid model output')):
            with self.assertRaisesRegex(ValueError, 'invalid model output'):
                self.run_v2_with_models()
        self.assertEqual(list(self.output.iterdir()), [old])
        self.assertEqual(digest(old), expected)

    def test_generation_contract_rejects_malformed_v2_and_swapped_files(self):
        result = self.run_v2_with_models()
        invalid = [
            ('status', 'failed', '没有通过'),
            ('separation_policy', 'newer', '未知分轨策略'),
            ('outputs', {k: v for k, v in result['outputs'].items() if k != 'vocals'}, '五条标准'),
            ('outputs', dict(result['outputs'], drums=result['outputs']['bass']), '不同文件'),
            ('outputs', dict(result['outputs'], vocals=result['outputs']['accompaniment'],
                             accompaniment=result['outputs']['vocals']), '摘要'),
            ('input_sha256', '0' * 64, '混音摘要'),
        ]
        for key, value, message in invalid:
            bad = dict(result, **{key: value})
            report = self.write_report(bad)
            if key == 'status':
                worker.write(report, {'checks': {'demucs_short_inference': bad}})
            with self.subTest(key=key, message=message), self.assertRaisesRegex(GenerationConflict, message):
                check_separation(report, self.mix_path)

        for block, key, value in (('roformer', 'ckpt_sha256', 'a' * 64), ('roformer', 'yaml_sha256', 'b' * 64),
                                  ('roformer', 'rotary_embedding_torch', '0.9.2'),
                                  ('subsplit', 'other_conservation', 'estimated_mix'),
                                  ('subsplit', 'demucs_weights', [])):
            tampered = copy.deepcopy(result)
            tampered[block][key] = value
            with self.subTest(key=key), self.assertRaises(GenerationConflict):
                check_separation(self.write_report(tampered), self.mix_path)
        tampered = copy.deepcopy(result)
        for key in ('outputs', 'output_audio_info'):
            fields = tampered[key]
            fields['vocals'], fields['accompaniment'] = fields['accompaniment'], fields['vocals']
        with self.assertRaisesRegex(GenerationConflict, '输出标签或摘要'):
            check_separation(self.write_report(tampered), self.mix_path)

    def test_top_level_v2_requires_valid_inference_even_without_a_step_policy(self):
        step = self.run_v2_with_models()
        step.pop('separation_policy')
        report = self.root/'demucs.json'

        def write(result):
            worker.write(report,dict(separation_policy=v2.POLICY_V2,
                                     checks=dict(demucs_short_inference=result)))

        write(dict(step,status='failed'))
        with self.assertRaisesRegex(GenerationConflict,'没有通过'):
            check_separation(report,self.mix_path)
        write(dict(step,status='passed',separation_policy=v2.POLICY_V1))
        with self.assertRaisesRegex(GenerationConflict,'声明的分轨策略不同'):
            check_separation(report,self.mix_path)
        write(dict(step,status='passed'))
        self.assertTrue(check_separation(report,self.mix_path)['valid'])

    def test_generation_contract_checks_file_headers_and_all_five_hashes(self):
        result = self.run_v2_with_models()
        report = self.write_report(result)
        for role, filename in result['outputs'].items():
            path = Path(filename)
            original = path.read_bytes()
            with self.subTest(role=role):
                sf.write(path, self.mix, SR, subtype='FLOAT')
                with self.assertRaisesRegex(GenerationConflict, '摘要'):
                    check_separation(report, self.mix_path)
                path.write_bytes(original)
        path = Path(result['outputs']['bass'])
        for wave, subtype in ((self.mix, 'PCM_16'), (self.mix[:-1], 'FLOAT')):
            sf.write(path, wave, SR, subtype=subtype)
            with self.assertRaisesRegex(GenerationConflict, '编码、采样率、声道或帧数'):
                check_separation(report, self.mix_path)

    def test_legacy_binding_is_byte_identical_and_v2_labels_only_stems(self):
        result = self.run_v2_with_models()
        project = self.root / 'vocal.json'
        vocal = result['output_audio_info']['vocals']
        worker.write(project, {'inputs': {'mix_audio_path': str(self.mix_path), 'mix_audio_sha256': digest(self.mix_path),
                                         'transcription_source': {'sha256': vocal['sha256']}}})
        original_ref = self.root / 'reference.txt'
        original_ref.write_text('comparison', encoding='utf-8')
        for policy in (None, v2.POLICY_V1, v2.POLICY_V2, 'unknown'):
            run = dict(result)
            if policy is None:
                del run['separation_policy']
            else:
                run['separation_policy'] = policy
            report = self.write_report(run)
            if policy == 'unknown':
                with self.assertRaisesRegex(ValueError, '未知分轨策略'):
                    accompaniment_sources.bind_inputs(project, report, (original_ref,))
                continue
            expected_method = v2.POLICY_V2 if policy == v2.POLICY_V2 else 'htdemucs'
            expected_sources = {}
            for role, name in {'mix': str(self.mix_path), **run['outputs']}.items():
                expected_sources[role] = {
                    'path': name, 'sha256': digest(name), 'duration_seconds': len(self.mix) / SR,
                    'sample_rate': SR, 'channels': 2, 'offset_seconds': 0.0,
                    'method': 'original_mix' if role == 'mix' else expected_method,
                }
            expected = {'version': 1, 'vocal_project': str(project), 'vocal_project_sha256': digest(project),
                        'demucs_report': str(report), 'demucs_report_sha256': digest(report),
                        'sources': expected_sources,
                        'references': [{'path': str(original_ref), 'sha256': digest(original_ref),
                                        'role': 'manual_comparison_only_not_recognizer_input'}],
                        'duration_seconds': len(self.mix) / SR, 'source_time_unit': 'original_song_seconds',
                        'independent_instruments_proven': False}
            if policy == v2.POLICY_V2:
                expected['separation_policy'] = policy
            actual = accompaniment_sources.bind_inputs(project, report, (original_ref,))
            self.assertEqual(json.dumps(actual).encode(), json.dumps(expected).encode())

    def test_legacy_report_keeps_original_four_role_contract(self):
        self.output.mkdir()
        outputs = {}
        for role in ('vocals', 'drums', 'bass', 'other'):
            path = self.output / f'{role}.wav'
            sf.write(path, np.zeros(100), 16000)
            outputs[role] = str(path)
        for fields in ({}, {'separation_policy': v2.POLICY_V1}):
            report = self.root / 'old.json'
            worker.write(report, {'checks': {'demucs_short_inference': {
                'input': str(self.mix_path), 'outputs': outputs, **fields,
            }}})
            self.assertEqual(check_separation(report, self.mix_path)['roles'], list(outputs))


class EntrypointsAndCancellation(OfflineFixture):
    def test_environment_dispatches_v2_under_timed_check_and_keeps_v1_default(self):
        for flags in ([], ['--separation-policy', v2.POLICY_V2]):
            report = self.root / 'environment.json'
            argv = ['check_environment.py', '--audio', str(self.mix_path), '--report', str(report),
                    '--output-dir', str(self.output), *flags]
            with (patch.object(sys, 'argv', argv),
                  patch.object(check_environment, 'REPORT', report),
                  patch.object(check_environment.subprocess, 'run', return_value=SimpleNamespace(stdout='gpu')),
                  patch.object(check_environment, 'check_gpu', return_value={'probe': True}),
                  patch.object(check_environment, 'prepare_demucs', return_value=object()) as legacy_load,
                  patch.object(check_environment, 'separate_audio', return_value={'version': 1}) as legacy_split,
                  patch.object(v2, 'separate_roformer_htdemucs_v2', return_value={'version': 2}) as hybrid_split,
                  redirect_stdout(io.StringIO())):
                self.assertEqual(check_environment.main(), 0)
                actual = worker.read(report)
            self.assertEqual(actual['checks']['cuda_tensor_fft_conv']['status'], 'passed')
            result = actual['checks']['demucs_short_inference']
            self.assertEqual(result['status'], 'passed')
            if flags:
                self.assertEqual((actual['separation_policy'], result['version']), (v2.POLICY_V2, 2))
                hybrid_split.assert_called_once_with(self.mix_path, self.output)
                legacy_load.assert_not_called()
                legacy_split.assert_not_called()
            else:
                self.assertNotIn('separation_policy', actual)
                self.assertEqual(result['version'], 1)
                legacy_load.assert_called_once()
                legacy_split.assert_called_once()
                hybrid_split.assert_not_called()

    def test_server_and_worker_reject_policy_on_resume_and_rearrange(self):
        spec = importlib.util.spec_from_file_location('server_separation_test', ROOT / '服务器制谱.py')
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        lyrics = self.root / 'lyrics.txt'
        lyrics.touch()
        task = self.root / 'task.json'
        for action, flags in (('resume', []), ('rearrange', ['--rearrange'])):
            for policy in (v2.POLICY_V1, v2.POLICY_V2):
                with self.subTest(action=action, policy=policy):
                    stdout = io.StringIO()
                    with redirect_stderr(stdout), self.assertRaises(SystemExit) as error:
                        server.main([str(self.mix_path), str(lyrics), '--resume-task', str(task),
                                     '--separation-policy', policy, *flags])
                    self.assertEqual(error.exception.code, 2)
                    self.assertIn('沿用已有分轨', stdout.getvalue())
                    with self.assertRaisesRegex(ValueError, '续跑或重编任务'):
                        worker.resume(SimpleNamespace(request={'action': action, 'separation_policy': policy}))
        self.assertEqual(worker.requested_separation_policy({'action': 'generate'}), v2.POLICY_V1)
        with self.assertRaisesRegex(ValueError, '未知分轨策略'):
            worker.requested_separation_policy({'action': 'generate', 'separation_policy': 'unknown'})

    def test_roformer_cancel_timeout_and_keyboard_interrupt_reap_the_child_group(self):
        for error in (worker.Cancelled('cancelled'), TimeoutError('timeout'), KeyboardInterrupt()):
            check_cancel = Mock(side_effect=[None, error])
            child = Mock(poll=Mock(return_value=None))
            with (self.subTest(error=type(error).__name__), patch.object(v2.subprocess, 'Popen', return_value=child) as spawn,
                  patch.object(v2, 'terminate_process_tree') as terminate,
                  self.assertRaises(type(error))):
                self.output.mkdir(exist_ok=True)
                v2.run_roformer(self.mix_path, self.output, self.python, self.model_dir, check_cancel, True)
            terminate.assert_called_once_with(child)
            launched = spawn.call_args
            self.assertIn('--allow-silent-stem', launched.args[0])
            self.assertEqual(launched.kwargs['env']['AUDIO_SEPARATOR_MODEL_DIR'], str(self.model_dir))
            for key, value in platform_runtime.process_group_options().items():
                self.assertEqual(launched.kwargs[key], value)

    def test_roformer_sigterm_reaps_the_child_group(self):
        child = Mock()
        self.output.mkdir()
        with (patch.object(v2, 'termination_requested', return_value=nullcontext(lambda: True)),
              patch.object(v2.subprocess, 'Popen', return_value=child),
              patch.object(v2, 'terminate_process_tree') as terminate,
              self.assertRaisesRegex(KeyboardInterrupt, '终止信号')):
            v2.run_roformer(self.mix_path, self.output, self.python, self.model_dir, lambda: None, False)
        terminate.assert_called_once_with(child)

    def test_operation_cancellation_uses_tree_shutdown(self):
        child = Mock()
        operation = SimpleNamespace(state={'message': 'testing'}, update=Mock(),
                                    check_cancel=Mock(side_effect=[None, worker.Cancelled('cancelled')]))
        with (patch.object(worker.subprocess, 'Popen', return_value=child) as spawn,
              patch.object(worker, 'terminate_process_tree') as terminate,
              self.assertRaises(worker.Cancelled)):
            worker.Operation.command(operation, [sys.executable], self.root / 'test.log')
        terminate.assert_called_once_with(child, grace_seconds=5)
        for key, value in platform_runtime.process_group_options().items():
            self.assertEqual(spawn.call_args.kwargs[key], value)

    def test_native_termination_targets_the_tree(self):
        child = Mock(pid=1234, poll=Mock(side_effect=[None, 1]))
        with (patch.object(platform_runtime.os, 'name', 'nt'),
              patch.object(subprocess, 'CREATE_NO_WINDOW', 0, create=True),
              patch.object(subprocess, 'run') as taskkill):
            platform_runtime.terminate_process_tree(child)
        self.assertEqual(taskkill.call_args.args[0], ['taskkill', '/PID', '1234', '/T', '/F'])
        child.wait.assert_called_once()
        child.wait.reset_mock()
        from signal import SIGTERM
        kill_signal = getattr(platform_runtime.signal, 'SIGKILL', 9)
        with (patch.object(platform_runtime.os, 'name', 'posix'),
              patch.object(platform_runtime.signal, 'SIGKILL', kill_signal, create=True),
              patch.object(platform_runtime.os, 'killpg', create=True) as killpg):
            platform_runtime.terminate_process_tree(child)
        self.assertEqual([call.args[0] for call in killpg.call_args_list], [1234, 1234])
        self.assertEqual([call.args[1] for call in killpg.call_args_list], [SIGTERM, kill_signal])


class TaskPins(OfflineFixture):
    def generate_fixture(self, policy=None, *, top_level=False):
        chosen = self.run_v2_with_models()
        lyrics = self.root / 'lyrics.txt'
        lyrics.write_text('歌词', encoding='utf-8')
        for name in ('third_party/ROSVOT/checkpoints/rosvot/model.pt', '.cache/tifa/model/TIFA-1.0-ST/model.pt'):
            required = self.root / name
            required.parent.mkdir(parents=True, exist_ok=True)
            required.touch()
        request = {'action': 'generate', 'audio': str(self.mix_path), 'lyrics': str(lyrics)}
        if policy is not None:
            request['separation_policy'] = policy
        else:
            chosen.pop('separation_policy')

        class PinRecorded(Exception):
            pass

        def script(file, args, log):
            if file == 'prepare_audio_input.py':
                output = args[args.index('--output') + 1]
                worker.write(output / 'preparation.json', {'status': 'verified', 'processing_audio': {
                    'path': str(self.mix_path), 'sha256': digest(self.mix_path),
                }})
                worker.write(output / 'validation.json', {'status': 'verified', 'audio': str(self.mix_path),
                    'source_sha256_after': digest(self.mix_path), 'audio_sha256': digest(self.mix_path)})
            elif file == 'check_environment.py':
                expected = ['--separation-policy', policy] if policy is not None else []
                self.assertEqual(args[6:], expected)
                step = dict(chosen, status='passed')
                report = {'checks': {'demucs_short_inference': step}}
                if top_level:
                    report['separation_policy'] = step.pop('separation_policy')
                worker.write(args[args.index('--report') + 1], report)
            elif file == 'rosvot_smoke.py':
                raise PinRecorded()
            else:
                self.fail(file)

        op = SimpleNamespace(request=request, path=self.root / 'request.json', result={}, script=script,
                             contract=worker.Operation.contract, check_cancel=lambda: None, update=Mock())
        op.contract = op.contract.__get__(op)
        tasks = self.root / 'tasks'
        with (patch.object(worker, 'ROOT', self.root), patch.object(worker, 'TASKS', tasks),
              patch.object(worker, 'WORKSPACE', self.root), patch.object(worker, 'PYTHON', self.python),
              patch.object(worker, 'WEB_PYTHON', self.python), patch.object(worker, 'generation_lock', nullcontext),
              self.assertRaises(PinRecorded)):
            worker.generate(op)
        path = Path(op.result['task_path'])
        return path, chosen

    def test_legacy_request_keeps_old_environment_cli_and_records_hashes(self):
        path, result = self.generate_fixture()
        pins = worker.read(path)['separation']
        self.assertEqual(pins['policy'], v2.POLICY_V1)
        self.assertEqual(pins['demucs_report_sha256'], digest(path.parent / 'reports/demucs.json'))
        self.assertEqual(pins['outputs_sha256'], {role: digest(name) for role, name in result['outputs'].items()})

    def test_top_level_v2_policy_is_used_in_generation_binding_and_resume(self):
        path, result = self.generate_fixture(v2.POLICY_V2, top_level=True)
        report = path.parent / 'reports/demucs.json'
        pins = worker.read(path)['separation']
        self.assertEqual(pins['policy'], v2.POLICY_V2)
        self.assertNotIn('separation_policy', worker.verify_saved_separation(report, pins, lambda: None))
        project = self.root / 'vocal.json'
        worker.write(project, {'inputs': {'mix_audio_path': str(self.mix_path), 'mix_audio_sha256': digest(self.mix_path),
                                         'transcription_source': {'sha256': digest(result['outputs']['vocals'])}}})
        binding = accompaniment_sources.bind_inputs(project, report)
        self.assertEqual(binding['separation_policy'], v2.POLICY_V2)
        self.assertEqual({binding['sources'][role]['method'] for role in v2.STEM_ROLES}, {v2.POLICY_V2})

    def test_each_v2_stem_and_report_tamper_stops_resume_and_rearrange_before_cache_seed(self):
        path, result = self.generate_fixture(v2.POLICY_V2)
        folder = path.parent
        demucs = folder / 'reports/demucs.json'
        self.assertEqual(worker.read(path)['separation']['policy'], v2.POLICY_V2)
        self.assertEqual(worker.read(path)['separation']['outputs_sha256'],
                         {role: digest(name) for role, name in result['outputs'].items()})
        vocal = Path(result['outputs']['vocals'])
        source = {'source': {'path': str(vocal), 'sha256': digest(vocal)}}
        worker.write(folder / 'refined/analysis.json', source)
        worker.write(folder / 'lyrics/characters_phonemes.json', source)
        (folder / 'arrangement/features').mkdir(parents=True)
        with (patch.object(worker, 'TASKS', self.root / 'tasks'), patch.object(worker, 'generation_lock', nullcontext),
              patch('pdf_delivery.check_refresh_request'), patch('reuse_audio_feature_cache.seed') as seed):
            for action in ('resume', 'rearrange'):
                op = SimpleNamespace(request={'action': action, 'task_path': str(path),
                                              'reuse_same_task_observations': True},
                                     result={}, update=Mock(), check_cancel=lambda: None)
                for role, name in {**result['outputs'], '报告': str(demucs)}.items():
                    target = Path(name)
                    original = target.read_bytes()
                    with self.subTest(action=action, role=role):
                        target.write_bytes(original + b' ')
                        with self.assertRaisesRegex(ValueError, role + '.*SHA-256'):
                            worker.resume(op)
                        target.write_bytes(original)
            seed.assert_not_called()
            self.assertFalse((folder / 'attempts').exists())


if __name__ == '__main__':
    unittest.main()
