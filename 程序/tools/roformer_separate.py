"""Run the pinned dual-stem RoFormer in its isolated Python environment."""
from __future__ import annotations

import argparse
from collections.abc import Mapping
from importlib import metadata
import json
import math
from pathlib import Path
import random
import time

import numpy as np
import soundfile as sf

from generation_contracts import digest

ROFORMER_CKPT_NAME = 'melband_roformer_instvox_duality_v2.ckpt'
ROFORMER_CKPT_SHA256 = 'b4a69558708f2857e36ac86a0e03ed95c4e3d8b9c5b8113963987d0d7df7e20f'
ROFORMER_YAML_NAME = 'config_melbandroformer_instvoc_duality.yaml'
ROFORMER_YAML_SHA256 = '62dbc3ecf29c7ac99df35003f8cb72da3348d646cb5e6d50e07323551c3d968f'
REQUIRED_ROTARY_VERSION = '0.6.5'
TARGET_SR = 44100
SEED = 20261005
MAX_GAIN_ERROR_DB = 0.5
MAX_RESIDUAL_DB = -18.0
MIN_CHANNEL_DB = -70.0
MIN_VOCALS_RELATIVE_DB = -55.0
ROFORMER_STEM_NAMES = {'vocals': ('vocals',), 'accompaniment': ('instrumental', 'other')}


def verify_roformer_model_files(model_dir, check_cancel=lambda: None):
    model_dir = Path(model_dir).expanduser().absolute()
    ckpt, config = (model_dir / name for name in (ROFORMER_CKPT_NAME, ROFORMER_YAML_NAME))
    for path in (ckpt, config):
        if not path.is_file():
            raise FileNotFoundError(f'缺少 RoFormer 离线模型文件 {path}，请检查 SMG_ROFORMER_MODEL_DIR。')
    for path, expected in ((ckpt, ROFORMER_CKPT_SHA256), (config, ROFORMER_YAML_SHA256)):
        actual = digest(path, check_cancel)
        if actual != expected:
            raise ValueError(f'RoFormer 模型 SHA-256 不符：{path}，预期 {expected}，实际 {actual}。')
    return ckpt, config


def require_rotary_version():
    package = 'rotary-embedding-torch'
    try:
        version = metadata.version(package)
    except metadata.PackageNotFoundError as error:
        raise RuntimeError(f'RoFormer 环境缺少 {package}=={REQUIRED_ROTARY_VERSION}。') from error
    if version != REQUIRED_ROTARY_VERSION:
        raise RuntimeError(f'RoFormer 需要 {package}=={REQUIRED_ROTARY_VERSION}，实际为 {version}。'
                           '错误版本可能使人声掩码全零。')
    return version


def stereo_rms(wave):
    return float(np.sqrt(np.mean(np.square(wave, dtype=np.float64))))


def rms_db(wave):
    # Use a finite floor below the smallest float32 sample for JSON diagnostics.
    return 20.0 * math.log10(max(stereo_rms(wave), 1e-100))


def audio_info(info):
    return {'samplerate': info.samplerate, 'channels': info.channels, 'frames': info.frames,
            'duration': info.duration, 'format': info.format, 'subtype': info.subtype}


def standardized_frame_count(frames, samplerate):
    # Use the exact ceiling even when the resampler rounds its length in float32.
    return (frames * TARGET_SR + samplerate - 1) // samplerate


def standardize_audio(audio_path):
    mix, samplerate = sf.read(audio_path, dtype='float32', always_2d=True)
    if mix.shape[1] not in (1, 2):
        raise ValueError(f'RoFormer 仅支持单声道或立体声，输入有 {mix.shape[1]} 个声道。')
    if not len(mix) or not np.isfinite(mix).all():
        raise ValueError('RoFormer 输入为空或含非有限值。')
    input_info = audio_info(sf.info(audio_path))
    if samplerate != TARGET_SR:
        import torch
        from torchaudio.functional import resample
        expected = standardized_frame_count(len(mix), samplerate)
        wave = torch.from_numpy(mix.T.copy())
        mix = resample(wave, samplerate, TARGET_SR).numpy().T
        if len(mix) == expected - 1:
            mix = np.pad(mix, ((0, 1), (0, 0)), mode='edge' if len(mix) else 'constant')
        elif len(mix) == expected + 1:
            mix = mix[:expected]
        elif len(mix) != expected:
            raise ValueError(f'RoFormer 重采样得到 {len(mix)} 帧，预期 {expected} 帧。')
    if mix.shape[1] == 1:
        mix = np.repeat(mix, 2, axis=1)
    if not np.isfinite(mix).all() or stereo_rms(mix) == 0:
        raise ValueError('RoFormer 输入静音或重采样后含非有限值。')
    return mix, input_info


def read_float_stem(path, frames):
    info = audio_info(sf.info(path))
    if (info['format'], info['subtype'], info['samplerate'], info['channels'], info['frames']) != (
            'WAV', 'FLOAT', TARGET_SR, 2, frames):
        raise ValueError(f'分轨 {path} 必须是 {frames} 帧、{TARGET_SR} Hz 的立体声 FLOAT WAV：{info}。')
    wave, samplerate = sf.read(path, dtype='float32', always_2d=True)
    if samplerate != TARGET_SR or wave.shape != (frames, 2) or not np.isfinite(wave).all():
        raise ValueError(f'分轨 {path} 回读后帧数、采样率或数值无效。')
    return wave, info


def validate_roformer_outputs(mix, vocals, accompaniment, *, allow_silent_stem=False):
    if mix.ndim != 2 or mix.shape[1] != 2 or not len(mix):
        raise ValueError('RoFormer 校验需要非空的立体声混音。')
    for name, wave in (('mix', mix), ('vocals', vocals), ('accompaniment', accompaniment)):
        if wave.shape != mix.shape or not np.isfinite(wave).all():
            raise ValueError(f'RoFormer {name} 帧数或声道不符，或音频含非有限值。')
    mix_rms = stereo_rms(mix)
    if mix_rms == 0:
        raise ValueError('RoFormer 输入静音。')
    mix_db = 20.0 * math.log10(mix_rms)
    vocals_db, accompaniment_db = map(rms_db, (vocals, accompaniment))
    if max(vocals_db, accompaniment_db) < mix_db + MIN_VOCALS_RELATIVE_DB:
        raise ValueError('RoFormer 两条分轨均接近静音。')
    if np.allclose(vocals, accompaniment):
        raise ValueError('RoFormer 返回了两条相同的分轨。')
    if not allow_silent_stem and vocals_db - mix_db < MIN_VOCALS_RELATIVE_DB:
        raise ValueError('RoFormer 全曲人声比混音低 55 dB 以上，请检查人声掩码和模型环境。')

    combined = vocals + accompaniment
    residual = mix - combined

    def measure(name, reference_db, reconstruction, difference, checked):
        gain_error = rms_db(reconstruction) - reference_db
        residual_db = rms_db(difference) - reference_db
        if checked and (not abs(gain_error) < MAX_GAIN_ERROR_DB or not residual_db <= MAX_RESIDUAL_DB):
            raise ValueError(f'RoFormer {name} 重建校验失败：增益偏差 {gain_error:.3f} dB，'
                             f'残差 {residual_db:.3f} dB。')
        return {'mix_rms_db': reference_db, 'gain_error_db': gain_error,
                'residual_db': residual_db, 'checked': checked}

    overall = measure('立体声', mix_db, combined, residual, True)
    per_channel = {}
    for index, label in enumerate(('L', 'R')):
        channel_db = rms_db(mix[:, index])
        per_channel[label] = measure(label, channel_db, combined[:, index], residual[:, index],
                                     channel_db > MIN_CHANNEL_DB)
    return {'gain_error_db': overall['gain_error_db'], 'residual_db': overall['residual_db'],
            'mix_rms_db': mix_db, 'vocals_rms_db': vocals_db, 'accompaniment_rms_db': accompaniment_db,
            'mix_minus_acc_db': rms_db(mix - accompaniment), 'per_channel': per_channel}


def roformer_stem_keys(source, model):
    if not isinstance(source, Mapping) or any(not isinstance(key, str) for key in source):
        raise ValueError('RoFormer 必须返回带名称的两条模型分轨。')
    # Bind the roles by label before checking the sum of the two waveforms.
    keys = {role: [key for key in source if key.casefold() in labels]
            for role, labels in ROFORMER_STEM_NAMES.items()}
    if len(keys['accompaniment']) > 1:
        model_names = {str(getattr(model, field, '')).casefold()
                       for field in ('primary_stem_name', 'secondary_stem_name')}
        keys['accompaniment'] = [key for key in keys['accompaniment'] if key.casefold() in model_names]
    if any(len(matches) != 1 for matches in keys.values()):
        raise ValueError(f'RoFormer 分轨缺少唯一的人声和伴奏标签：{list(source)}。')
    return {role: matches[0] for role, matches in keys.items()}


def separate(audio_path, output_dir, model_dir, *, allow_silent_stem=False, separator_factory=None):
    rotary_version = require_rotary_version()
    ckpt, config = verify_roformer_model_files(model_dir)
    import torch
    if not torch.cuda.is_available():
        raise RuntimeError('RoFormer 分轨需要 CUDA，请检查 SMG_ROFORMER_PYTHON 对应环境。')
    if separator_factory is None:
        from audio_separator.separator import Separator
        separator_factory = Separator

    mix, input_info = standardize_audio(audio_path)
    frames = len(mix)
    peak = float(np.max(np.abs(mix)))
    scale = max(1.0, peak / 0.85)
    mix_in = (mix / scale).T.astype(np.float32, copy=False)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    random.seed(SEED)
    np.random.seed(SEED)
    torch.manual_seed(SEED)
    torch.cuda.reset_peak_memory_stats()
    started = time.perf_counter()
    sep = separator_factory(model_file_dir=str(ckpt.parent), output_dir=str(output_dir),
                            use_autocast=False, use_soundfile=True, sample_rate=TARGET_SR, log_level=40)
    if sep.use_autocast is not False:
        raise RuntimeError('RoFormer 双输出推理要求关闭 autocast。')
    # Even a cached checkpoint can trigger a download of the upstream model list.
    sep.download_model_files = lambda model_filename: (
        ROFORMER_CKPT_NAME, 'MDXC', 'melband_roformer_instvox_duality_v2', str(ckpt), str(config))
    sep.load_model(model_filename=ROFORMER_CKPT_NAME)
    model = sep.model_instance
    if getattr(model, 'use_autocast', False):
        raise RuntimeError('RoFormer 模型启用了 autocast。')
    override = model._use_model_segment_override(mix_in.shape[1] / TARGET_SR)
    with torch.inference_mode():
        source = model.demix(mix=mix_in, override_model_segment_size=override)
    torch.cuda.synchronize()
    elapsed = time.perf_counter() - started

    keys = roformer_stem_keys(source, model)
    stems = {}
    for role, key in keys.items():
        wave = np.asarray(source[key], dtype=np.float32)
        if wave.ndim != 2 or wave.shape[0] != 2 or wave.shape[1] < frames or not np.isfinite(wave).all():
            raise ValueError(f'RoFormer {role} 输出形状或数值无效：{wave.shape}。')
        stems[role] = wave[:, :frames].T * scale
    metrics = validate_roformer_outputs(mix, **stems, allow_silent_stem=allow_silent_stem)
    stem_info = {}
    for role, wave in stems.items():
        target = output_dir / f'{role}.wav'
        sf.write(target, wave, TARGET_SR, subtype='FLOAT')
        _, info = read_float_stem(target, frames)
        stem_info[role] = dict(info, sha256=digest(target), model_stem=keys[role])

    packages = {'rotary-embedding-torch': rotary_version}
    for name in ('audio-separator', 'torch', 'torchaudio', 'numpy', 'soundfile'):
        try:
            packages[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            packages[name] = None
    return {
        'elapsed_seconds': round(elapsed, 6), 'peak_allocated_bytes': torch.cuda.max_memory_allocated(),
        'input_info': input_info, 'standardized_info': {
            'samplerate': TARGET_SR, 'channels': 2, 'frames': frames, 'dtype': 'float32',
            'resampled': input_info['samplerate'] != TARGET_SR,
        },
        'stems': stem_info, 'gain_scale': scale, **metrics,
        'model': {'ckpt': str(ckpt), 'ckpt_sha256': ROFORMER_CKPT_SHA256, 'yaml': str(config),
                  'yaml_sha256': ROFORMER_YAML_SHA256, 'use_autocast': False, 'seed': SEED},
        'packages': packages,
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--audio', type=Path, required=True)
    parser.add_argument('--output-dir', type=Path, required=True)
    parser.add_argument('--model-dir', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--allow-silent-stem', action='store_true')
    args = parser.parse_args(argv)
    try:
        report = separate(args.audio, args.output_dir, args.model_dir,
                          allow_silent_stem=args.allow_silent_stem)
    except (ValueError, OSError, RuntimeError, ImportError, AttributeError) as error:
        parser.exit(1, f'RoFormer: {error}\n')
    args.report.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + '\n',
                           encoding='utf-8')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
