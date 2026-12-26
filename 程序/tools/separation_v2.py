"""Offline RoFormer vocals/accompaniment followed by an htdemucs sub-split."""
from __future__ import annotations

import os
from pathlib import Path
import pickle
import random
import re
import subprocess
from tempfile import TemporaryDirectory, TemporaryFile
import time

from generation_contracts import digest, read
from platform_runtime import (process_group_options, roformer_paths, terminate_process_tree,
                              termination_requested)

POLICY_V1 = 'htdemucs_v1'
POLICY_V2 = 'roformer_htdemucs_v2'
SUPPORTED_POLICIES = (POLICY_V1, POLICY_V2)
STEM_ROLES = ('vocals', 'accompaniment', 'drums', 'bass', 'other')
OTHER_CONSERVATION = 'accompaniment_minus_drums_bass'
MAX_CONSERVATION_ERROR = 1e-4
DEMUCS_MODEL = 'htdemucs'
DEMUCS_SETTINGS = {'shifts': 1, 'split': True, 'overlap': 0.25, 'segment_seconds': 7, 'device': 'cuda'}
ROOT = Path(__file__).resolve().parents[1]


def report_separation_policy(report):
    top_policy = report.get('separation_policy')
    step = report.get('checks', {}).get('demucs_short_inference', {})
    step_policy = step.get('separation_policy')
    if top_policy is not None and step_policy is not None and top_policy != step_policy:
        raise ValueError('分轨报告与推理步骤声明的分轨策略不同。')
    policy = step_policy if step_policy is not None else top_policy
    if policy is None:
        return POLICY_V1
    if policy not in SUPPORTED_POLICIES:
        raise ValueError(f'未知分轨策略 {policy!r}。')
    return policy


def demucs_checksum_prefix(source):
    if not isinstance(source, str) or not source.startswith('https://dl.fbaipublicfiles.com/demucs/'):
        return None
    match = re.fullmatch(r'[a-f0-9]+-([a-f0-9]{8})\.th', source.rsplit('/', 1)[-1])
    return match[1] if match else None


def verify_demucs_weights(check_cancel=lambda: None):
    import yaml
    from demucs.pretrained import REMOTE_ROOT, _parse_remote_files

    manifest = _parse_remote_files(REMOTE_ROOT / 'files.txt')
    bag = yaml.safe_load((REMOTE_ROOT / f'{DEMUCS_MODEL}.yaml').read_text(encoding='utf-8'))
    weights = []
    for signature in bag['models']:
        url = manifest[signature]
        name = url.rsplit('/', 1)[-1]
        prefix = demucs_checksum_prefix(url)
        if not prefix or not name.startswith(signature + '-'):
            raise ValueError(f'Demucs 官方清单中的权重地址或摘要前缀无效：{url}。')
        path = ROOT / '.cache/torch/hub/checkpoints' / name
        if not path.is_file():
            raise FileNotFoundError(f'缺少 Demucs 离线缓存权重 {path}。')
        sha256 = digest(path, check_cancel)
        if not sha256.startswith(prefix):
            raise ValueError(f'Demucs 离线缓存权重 SHA-256 不符：{path}，预期前缀 {prefix}。')
        weights.append({'path': str(path), 'source': url, 'bytes': path.stat().st_size,
                        'sha256': sha256, 'cached_before_run': True})
    if not weights:
        raise ValueError('Demucs 官方配置缺少模型权重。')
    return bag, weights


def load_offline_demucs(bag, weights):
    from demucs.apply import BagOfModels
    from demucs.states import load_model

    models = []
    for weight in weights:
        path = Path(weight['path'])
        try:
            model = load_model(path)
        except pickle.UnpicklingError as error:
            if 'Weights only load failed' not in str(error):
                raise
            from check_environment import legacy_official_demucs_checkpoint
            with legacy_official_demucs_checkpoint():
                model = load_model(path)
        models.append(model)
    return BagOfModels(models, bag.get('weights'), bag.get('segment')).eval()


def run_roformer(audio_path, output_dir, roformer_python, model_dir, check_cancel, allow_silent_stem):
    report_path = output_dir / 'roformer.json'
    command = [str(roformer_python), '-E', '-s', '-B', '-X', 'utf8',
               str(Path(__file__).with_name('roformer_separate.py')),
               '--audio', str(audio_path), '--output-dir', str(output_dir),
               '--model-dir', str(model_dir), '--report', str(report_path)]
    if allow_silent_stem:
        command.append('--allow-silent-stem')
    env = dict(os.environ, AUDIO_SEPARATOR_MODEL_DIR=str(model_dir))
    with termination_requested() as stopped, TemporaryFile(dir=output_dir) as log:
        check_cancel()
        child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                 env=env, **process_group_options())
        try:
            while True:
                if stopped():
                    raise KeyboardInterrupt('RoFormer 分轨收到终止信号。')
                check_cancel()
                if child.poll() is not None:
                    break
                time.sleep(0.1)
        except BaseException:
            terminate_process_tree(child)
            raise
        if child.returncode:
            end = log.seek(0, os.SEEK_END)
            log.seek(max(0, end - 8192))
            lines = log.read().decode('utf-8', errors='replace').strip().splitlines()
            detail = lines[-1] if lines else f'退出码 {child.returncode}'
            raise RuntimeError(f'RoFormer 分轨失败：{detail}')
    return read(report_path)


def split_accompaniment(model, accompaniment):
    import numpy as np
    import torch
    from demucs.apply import apply_model
    from roformer_separate import SEED, TARGET_SR, stereo_rms

    roles = tuple(model.sources)
    if (model.samplerate, model.audio_channels) != (TARGET_SR, 2) or any(
            roles.count(name) != 1 for name in ('drums', 'bass')):
        raise ValueError('Demucs 子分轨模型必须支持 44100 Hz 立体声，并提供鼓和贝斯。')
    scale = stereo_rms(accompaniment)
    if not np.isfinite(scale):
        raise ValueError('Demucs 伴奏输入含非有限值。')
    if scale == 0:
        # A valid a cappella recording can have an exactly silent accompaniment.
        return np.zeros_like(accompaniment), np.zeros_like(accompaniment), {
            'inference_seconds': 0.0, 'peak_allocated_bytes': 0, 'silent_accompaniment': True,
        }
    if not torch.cuda.is_available():
        raise RuntimeError('Demucs 伴奏子分轨需要 CUDA。')

    wave = torch.from_numpy(accompaniment.T.copy()) / scale
    random.seed(SEED)
    np.random.seed(SEED)
    torch.manual_seed(SEED)
    torch.cuda.reset_peak_memory_stats()
    torch.cuda.synchronize()
    started = time.perf_counter()
    settings = DEMUCS_SETTINGS
    with torch.inference_mode():
        sources = apply_model(model, wave[None], device=settings['device'], shifts=settings['shifts'],
                              split=settings['split'], overlap=settings['overlap'],
                              segment=settings['segment_seconds'], progress=True)[0]
    torch.cuda.synchronize()
    elapsed = time.perf_counter() - started
    sources = sources.cpu().numpy()
    if sources.shape != (len(roles), 2, len(accompaniment)) or not np.isfinite(sources).all():
        raise ValueError(f'Demucs 子分轨结果形状或数值无效：{sources.shape}。')
    drums, bass = (sources[roles.index(name)].T.astype(np.float32, copy=False) * scale
                   for name in ('drums', 'bass'))
    return drums, bass, {
        'inference_seconds': round(elapsed, 6), 'peak_allocated_bytes': torch.cuda.max_memory_allocated(),
        'silent_accompaniment': False,
    }


def separate_roformer_htdemucs_v2(audio_path, output_dir, *, demucs_model=None, roformer_python=None,
                                model_dir=None, check_cancel=None, allow_silent_stem=False):
    import numpy as np
    import soundfile as sf
    from roformer_separate import (SEED, TARGET_SR, read_float_stem, standardized_frame_count,
                                   verify_roformer_model_files)

    check_cancel = check_cancel or (lambda: None)
    default_python, default_model_dir = roformer_paths()
    python = Path(default_python if roformer_python is None else roformer_python).expanduser().absolute()
    model_dir = Path(default_model_dir if model_dir is None else model_dir).expanduser().absolute()
    if not python.is_file():
        raise FileNotFoundError(f'找不到 RoFormer Python {python}，请检查 SMG_ROFORMER_PYTHON。')
    check_cancel()
    verify_roformer_model_files(model_dir, check_cancel)
    bag, weights = verify_demucs_weights(check_cancel)
    audio_path, output_dir = Path(audio_path).resolve(), Path(output_dir).resolve()
    mixed_info = sf.info(audio_path)
    frames = standardized_frame_count(mixed_info.frames, mixed_info.samplerate)
    input_sha256 = digest(audio_path, check_cancel)
    output_dir.parent.mkdir(parents=True, exist_ok=True)

    with TemporaryDirectory(prefix='.separation-v2-', dir=output_dir.parent) as temp:
        stage = Path(temp)
        roformer = run_roformer(audio_path, stage, python, model_dir, check_cancel, allow_silent_stem)
        standardized = roformer['standardized_info']
        if (standardized['samplerate'], standardized['channels'], standardized['frames']) != (TARGET_SR, 2, frames):
            raise ValueError('RoFormer 报告中的标准化帧数、采样率或声道与输入不符。')

        audio_infos = {}
        for role in STEM_ROLES[:2]:
            check_cancel()
            target = stage / f'{role}.wav'
            stem, info = read_float_stem(target, frames)
            info['sha256'] = digest(target, check_cancel)
            if info['sha256'] != roformer['stems'][role]['sha256']:
                raise ValueError(f'RoFormer {role} 文件与离线报告的摘要不同。')
            audio_infos[role] = info
            if role == 'accompaniment':
                accompaniment = stem
        check_cancel()
        if demucs_model is None:
            demucs_model = load_offline_demucs(bag, weights)
        drums, bass, subsplit = split_accompaniment(demucs_model, accompaniment)
        check_cancel()
        other = (accompaniment - drums) - bass
        for role, stem in (('drums', drums), ('bass', bass), ('other', other)):
            sf.write(stage / f'{role}.wav', stem, TARGET_SR, subtype='FLOAT')

        split_stems = []
        for role in STEM_ROLES[2:]:
            check_cancel()
            target = stage / f'{role}.wav'
            stem, audio_infos[role] = read_float_stem(target, frames)
            audio_infos[role]['sha256'] = digest(target, check_cancel)
            split_stems.append(stem)
        disk_drums, disk_bass, disk_other = split_stems
        error = float(np.max(np.abs(((disk_drums + disk_bass) + disk_other) - accompaniment)))
        if not error < MAX_CONSERVATION_ERROR:
            raise ValueError(f'Demucs 子分轨的伴奏重建最大误差为 {error:.6g}。')

        roformer.update(roformer['model'], rotary_embedding_torch=roformer['packages']['rotary-embedding-torch'])
        subsplit.update(model=DEMUCS_MODEL, other_conservation=OTHER_CONSERVATION,
                        max_conservation_error=error, demucs_weights=weights)
        check_cancel()
        if not output_dir.exists():
            stage.rename(output_dir)
        else:
            for role in STEM_ROLES:
                (stage / f'{role}.wav').replace(output_dir / f'{role}.wav')
            (stage / 'roformer.json').replace(output_dir / 'roformer.json')

    return {
        'input': str(audio_path), 'input_sha256': input_sha256, 'input_duration_seconds': mixed_info.duration,
        'output_duration_seconds': frames / TARGET_SR, 'standardized_input_info': standardized,
        'separation_policy': POLICY_V2, 'outputs': {role: str(output_dir / f'{role}.wav') for role in STEM_ROLES},
        'output_audio_info': audio_infos, 'roformer': roformer, 'subsplit': subsplit,
        'settings': dict(DEMUCS_SETTINGS),
        'inference_seconds': round(roformer['elapsed_seconds'] + subsplit['inference_seconds'], 6),
        'peak_allocated_bytes': max(roformer['peak_allocated_bytes'], subsplit['peak_allocated_bytes']),
        'random_shift_seed': SEED, 'quality': '已核验 RoFormer 重建增益、残差和 Demucs 伴奏重建误差。',
    }
