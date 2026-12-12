"""Drum-adaptive harmony windows and a read-only replay binding."""
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
import json
import math
from pathlib import Path
import re
from zipfile import BadZipFile
from zlib import error as ZlibError

import numpy as np

from workspace_location import local_path

METHOD = 'harmonic_drum_adaptive'
POLICY = {'version': 1, 'ratio_start': 0.20, 'ratio_width': 0.35}
WINDOW_FIELDS = frozenset(('accompaniment_rms', 'harmonic_rms', 'drum_rms', 'drum_ratio', 'keep_acc',
                           'source_chromas', 'active_source_weights', 'harmonic_source_quality',
                           'candidates', 'decoding_chroma', 'below_harmonic_analysis_energy_floor',
                           'bass_line_pc', 'bass_line_reason', 'selected'))


class InvalidHarmonyInput(ValueError):
    """An available harmony input failed integrity or format checks."""


def _is_sha256(value):
    return isinstance(value, str) and re.fullmatch(r'[a-f0-9]{64}', value) is not None


@dataclass(frozen=True)
class DrumTrack:
    mono: np.ndarray
    sample_rate: int
    binding: dict

    def rms(self, start, end):
        offset = self.binding['offset_seconds']
        first = max(0, int((start - offset) * self.sample_rate))
        last = min(len(self.mono), int((end - offset) * self.sample_rate))
        return float(np.sqrt(np.mean(self.mono[first:last] ** 2))) if last > first else 0.0


def read_drums(source):
    import soundfile as sf

    if not source or not source.get('path'):
        return None
    path = Path(local_path(source['path']))
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    digest = sha256(raw).hexdigest()
    if 'sha256' in source and source['sha256'] != digest:
        raise InvalidHarmonyInput(f'鼓轨 SHA-256 校验失败：{path}')
    try:
        offset = float(source.get('offset_seconds', 0.0))
        wave, sr = sf.read(BytesIO(raw), dtype='float32', always_2d=True)
        if not math.isfinite(offset) or sr <= 0 or not np.isfinite(wave).all():
            raise ValueError('鼓轨偏移、采样率或采样值无效')
    except (RuntimeError, TypeError, ValueError) as exc:
        raise InvalidHarmonyInput(f'鼓轨无法读取：{path}，{exc}') from exc
    return DrumTrack(wave.mean(axis=1), sr, dict(source_sha256=digest, offset_seconds=offset))


def accompaniment_retention(drum_ratio):
    return max(0.0, min(1.0, 1.0 - max(0.0, (drum_ratio - POLICY['ratio_start']) / POLICY['ratio_width'])))


def window_energy(features, drums, start, end, accompaniment_rms):
    stem_rms = [float(features[name].rms[features[name].window(start, end)].mean())
                if name in features else 0.0 for name in ('other', 'bass')]
    harmonic_rms = math.hypot(*stem_rms) if 'other' in features or 'bass' in features else accompaniment_rms
    drum_rms = drums.rms(start, end)
    ratio = drum_rms / (drum_rms + harmonic_rms + 1e-9)
    return dict(harmonic_rms=harmonic_rms, drum_rms=drum_rms, drum_ratio=ratio,
                keep_acc=accompaniment_retention(ratio))


def chroma_weights(active, keep_acc):
    if keep_acc is None or 'other' not in active:
        return active
    scaled = dict(active)
    for name in ('accompaniment', 'mix'):
        if name in scaled:
            scaled[name] *= keep_acc
            if scaled[name] <= 1e-6:
                del scaled[name]
    return scaled


def read_cached_feature(source, cache_dir, *, expected_npz_sha256=None):
    """Read a CQT cache and return the exact digest of the bytes used."""
    from accompaniment_analysis import Features, HIGH_MIDI, LOW_MIDI, VERSION, feature_cache_token

    source_digest = source.get('sha256')
    if not _is_sha256(source_digest):
        raise InvalidHarmonyInput('和声分轨没有有效的完整 SHA-256')
    token = feature_cache_token(source_digest)
    target = Path(local_path(Path(cache_dir) / (token + '.npz')))
    try:
        raw = target.read_bytes()
        metadata = target.with_suffix('.json')
        meta = json.loads(metadata.read_bytes())
        if not isinstance(meta, dict) or type(meta.get('version')) is not int or meta['version'] != VERSION:
            raise ValueError('CQT 缓存版本无效')
        if meta.get('source_sha256') != source_digest:
            raise ValueError('CQT 缓存的源音频 SHA-256 不符')
        digest = sha256(raw).hexdigest()
        if (('npz_sha256' in meta and meta['npz_sha256'] != digest)
                or (expected_npz_sha256 is not None and expected_npz_sha256 != digest)):
            raise ValueError('CQT .npz SHA-256 校验失败')
        with np.load(BytesIO(raw), allow_pickle=False) as arrays:
            times, activations, rms, flux = (arrays[name] for name in ('times', 'activations', 'rms', 'flux'))
        if (times.ndim != 1 or not times.size or activations.shape != (HIGH_MIDI - LOW_MIDI + 1, times.size)
                or rms.shape != times.shape or flux.shape != times.shape):
            raise ValueError('CQT 缓存数组维度无效')
        if any(a.dtype.kind not in 'fiu' or not np.isfinite(a).all() or np.any(a < 0)
               for a in (times, activations, rms, flux)):
            raise ValueError('CQT 缓存数组含非有限、负数或非法数值')
        if np.any(times[1:] <= times[:-1]):
            raise ValueError('CQT 缓存时间没有严格递增')
        attacks = meta['attacks']
        if not isinstance(attacks, list) or not all(
                isinstance(a, dict) and all(isinstance(a.get(k), (int, float)) and math.isfinite(a[k])
                                           for k in ('seconds', 'strength'))
                and isinstance(a.get('pitches'), list) for a in attacks):
            raise ValueError('CQT 缓存的起音记录无效')
    except (BadZipFile, EOFError, KeyError, TypeError, ValueError, OverflowError, ZlibError) as exc:
        raise InvalidHarmonyInput(f'CQT 缓存损坏：{target}，{exc}') from exc
    return Features(times, activations, rms, flux, attacks, source), digest


def read_harmony_features(sources, cache_dirs, *, extract_missing_to=None):
    from accompaniment_analysis import HARMONY_FEATURE_ROLES, extract_features
    from score_export import sha256 as file_sha256

    features, bindings, missing = {}, {}, []
    for name in HARMONY_FEATURE_ROLES:
        if name not in sources:
            continue
        source = sources[name]
        for folder in cache_dirs:
            try:
                feature, digest = read_cached_feature(source, folder)
            except FileNotFoundError:
                continue
            break
        else:
            if extract_missing_to is None:
                missing.append(name)
                continue
            print('分析音轨:', name, flush=True)
            extract_features(source, extract_missing_to, name)
            feature, digest = read_cached_feature(source, extract_missing_to)
        try:
            source_digest = file_sha256(source['path'])
        except FileNotFoundError:
            missing.append(name)
            continue
        if source_digest != source['sha256']:
            raise InvalidHarmonyInput(f'{name} 分轨的源音频 SHA-256 校验失败')
        features[name] = feature
        bindings[name] = dict(source_sha256=source_digest, npz_sha256=digest)
    if missing:
        raise FileNotFoundError(f'缺少和声分轨或 CQT 缓存：{", ".join(missing)}')
    return features, bindings


def print_cache_dirs(source_dir):
    source_dir = Path(source_dir)
    native = source_dir.parent / 'arrangement/features'
    siblings = sorted(source_dir.parent.parent.glob('*/arrangement/features'))
    return (native, *(p for p in siblings if p != native))


def is_current(shared):
    marker = shared.get('method', {}).get(METHOD, {})
    windows = shared.get('harmony_windows')
    return marker.get('version') == POLICY['version'] and isinstance(windows, list) and all(
        isinstance(w, dict) and WINDOW_FIELDS <= w.keys() for w in windows)


def refresh_shared(shared, vocal, cache_dirs, *, extract_missing_to=None, require_inputs=False):
    """Return a private Arm 4 analysis at the accepted vocal project's current clock."""
    from accompaniment_analysis import SongClock, build_harmony_windows

    if is_current(shared):
        return shared
    binding = shared.get('input_binding', {})
    sources = binding.get('sources', {})
    if 'accompaniment' not in sources or not vocal:
        if require_inputs:
            raise FileNotFoundError('缺少正式谱的伴奏音轨绑定或认可人声工程')
        return shared
    drums = read_drums(sources.get('drums'))
    if drums is None:
        if require_inputs:
            raise FileNotFoundError('缺少正式谱的鼓轨或鼓轨来源绑定')
        return shared
    try:
        features, inputs = read_harmony_features(sources, cache_dirs, extract_missing_to=extract_missing_to)
    except FileNotFoundError:
        if require_inputs:
            raise
        return shared
    method = shared.get('method', {})
    quality_version = method.get('harmonic_source_quality', {}).get('version', 2)
    if method.get('source_coverage_quality') and quality_version == 2:
        from source_accompaniment_quality import refine_attacks
        for name, feature in features.items():
            if name not in ('mix', 'bass'):
                refine_attacks(feature, mix=features.get('mix'))
    windows, segments = build_harmony_windows(features, SongClock(vocal), binding['duration_seconds'],
                                               quality_version, drums)
    result = deepcopy(shared)
    if 'harmonic_source_quality' not in method:
        from harmonic_low_register import POLICY as LOW_REGISTER
        result.setdefault('method', {})['harmonic_source_quality'] = dict(LOW_REGISTER)
    result['method'][METHOD] = dict(POLICY)
    result['harmonic_drum_adaptive_inputs'] = {**inputs, 'drums': drums.binding}
    result['harmony_windows'], result['harmony'] = windows, segments
    return result


def _digest(value):
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                             separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def _clock_digest(vocal):
    return _digest([vocal['timing'], vocal['statistics'], vocal['notation']])


def replay_evidence(shared, vocal):
    if not is_current(shared):
        return None
    payload = deepcopy(dict(policy=shared['method'][METHOD], inputs=shared['harmonic_drum_adaptive_inputs'],
                            original_clock_sha256=_clock_digest(vocal), windows=shared['harmony_windows'],
                            harmony=shared['harmony']))
    return {**payload, 'sha256': _digest(payload)}


def restore_evidence(shared, vocal, evidence):
    """Verify and apply the embedded original-clock windows without reading tracks."""
    payload = {k: v for k, v in evidence.items() if k != 'sha256'}
    if (payload.get('policy') != POLICY or evidence.get('sha256') != _digest(payload)
            or payload.get('original_clock_sha256') != _clock_digest(vocal)):
        raise InvalidHarmonyInput('和声重放记录的策略、SHA-256 或原拍轴不符')
    from accompaniment_analysis import HARMONY_FEATURE_ROLES
    sources = shared['input_binding']['sources']
    inputs = payload['inputs']
    expected_roles = {name for name in HARMONY_FEATURE_ROLES if name in sources} | {'drums'}
    if set(inputs) != expected_roles:
        raise InvalidHarmonyInput('和声重放记录的分轨列表不符')
    for name, item in inputs.items():
        source = sources.get(name, {})
        digest = item.get('source_sha256')
        if not _is_sha256(digest) or source.get('sha256', digest) != digest:
            raise InvalidHarmonyInput(f'和声重放记录的 {name} 源音频 SHA-256 不符')
        if (name == 'drums' and item.get('offset_seconds') != float(source.get('offset_seconds', 0.0))
                or name != 'drums' and not _is_sha256(item.get('npz_sha256'))):
            raise InvalidHarmonyInput(f'和声重放记录的 {name} 偏移或缓存 SHA-256 不符')
    result = deepcopy(shared)
    method = result.setdefault('method', {})
    if 'harmonic_source_quality' not in method:
        from harmonic_low_register import POLICY as LOW_REGISTER
        method['harmonic_source_quality'] = dict(LOW_REGISTER)
    method[METHOD] = dict(POLICY)
    result['harmony_windows'] = deepcopy(payload['windows'])
    result['harmony'] = deepcopy(payload['harmony'])
    result['harmonic_drum_adaptive_inputs'] = deepcopy(inputs)
    if not is_current(result):
        raise InvalidHarmonyInput('和声重放记录缺少完整的 Arm 4 拍窗字段')
    return result
