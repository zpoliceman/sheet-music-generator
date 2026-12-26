"""Protocol 8 measurements. The archived four-view record is an independent input."""
from base64 import b64decode, b64encode
from bisect import bisect_left, bisect_right
from collections import defaultdict
from functools import lru_cache
from math import gcd, isfinite, log10
from pathlib import Path
import zlib

import numpy as np
import soundfile as sf
from scipy.fft import rfft
from scipy.signal import resample_poly

from accompaniment_analysis import SongClock
from accompaniment_observations_v38 import US, check, sealed
from accompaniment_plan_v39 import _family_rows
from harmony_v2_guitar import _digest
from instrumental_entry_gate import _mono, checked_path, digest_file
from workspace_location import local_path

LEGACY_FEATURE_VERSION = 'acoustic-v311-1'
FEATURE_VERSION = 'acoustic-v311-2'
VOCAL_LEAKAGE_POWER = .08
LOW_MIDI, HIGH_MIDI, SLICES = 40, 76, 16
SHAPE = (HIGH_MIDI - LOW_MIDI + 1, SLICES)
CQT_BUDGET = 100_000
CQT_STEPS_DB = (1, 2, 3, 4, 6)
STEMS = {'other': 'other_rms_db', 'accompaniment': 'acc_rms_db',
         'vocals': 'vocal_rms_db', 'drums': 'drum_rms_db'}
SILENT_DB = -65
MATRIX_STATUSES = ('measured', 'reprojected')
PROBE_METRICS = ('predecessor_drop_db', 'glide_score', 'pluck_transient_ratio',
                 'target_band_db', 'target_contrast_db', 'target_rise_db')


def pack_contours(matrices):
    """Pack pitch differences, with the integer dB step in the first byte."""
    values = np.asarray(matrices)
    if values.ndim != 3 or values.shape[1:] != SHAPE or np.any(
            (values < -96) | (values > 0) | (values != np.rint(values))):
        raise ValueError('协议 8 小节频谱矩阵无效')
    for step in CQT_STEPS_DB:
        quantized = np.rint(values / step).astype(np.int8)
        differences = np.diff(quantized, axis=1, prepend=np.zeros_like(quantized[:, :1, :]))
        packed = b64encode(bytes([step]) + zlib.compress(differences.tobytes(), 9)).decode('ascii')
        if len(packed) < CQT_BUDGET:
            return packed
    return None


def bar_contours(features):
    """Return {measure: 37×16 int8 ndarray}, or an empty mapping without audio."""
    packed = features.get('bar_cqt_db')
    if packed is None:
        return {}
    metrics = features['bar_metrics']
    size = len(metrics) * SHAPE[0] * SHAPE[1]
    if not isinstance(packed, str) or len(packed) >= CQT_BUDGET:
        raise ValueError('协议 8 小节频谱超过存储上限')
    data = b64decode(packed, validate=True)
    if not data or data[0] not in CQT_STEPS_DB:
        raise ValueError('协议 8 小节频谱量化步长无效')
    stream = zlib.decompressobj()
    raw = stream.decompress(data[1:], size + 1)
    if len(raw) != size or not stream.eof or stream.unused_data:
        raise ValueError('协议 8 小节频谱压缩长度不符')
    differences = np.frombuffer(raw, np.int8).reshape(len(metrics), *SHAPE)
    matrices = np.cumsum(differences, axis=1, dtype=np.int16) * data[0]
    if np.any((matrices < -96) | (matrices > 0)):
        raise ValueError('协议 8 小节频谱分贝值越界')
    return {row['measure']: matrix for row, matrix in zip(metrics, matrices.astype(np.int8))}


def _db(power, floor=-120):
    return 10 * log10(max(10 ** (floor / 10), float(power)))


def _source(shared, stem, source_dir):
    spec = shared.get('input_binding', {}).get('sources', {}).get(stem, {})
    if spec.get('path'):
        path = Path(local_path(spec['path']))
        if source_dir is not None and not path.is_absolute():
            path = Path(source_dir) / path
    elif source_dir is not None:
        path = Path(source_dir) / (stem + '.wav')
    else:
        return None
    path = checked_path(path)
    if not path.is_file():
        return None
    if spec.get('sha256') and digest_file(path) != spec['sha256']:
        raise ValueError('协议 8 声学分轨 SHA-256 不符 ' + stem)
    samples, rate = sf.read(path, dtype='float32', always_2d=True)
    return samples, rate, float(spec.get('offset_seconds', 0))


def _resample(samples, rate, wanted):
    divisor = gcd(rate, wanted)
    return resample_poly(samples, wanted // divisor, rate // divisor) if rate != wanted else samples


@lru_cache(maxsize=1)
def _cqt_basis():
    rate = 4000
    hz = 440 * 2 ** ((np.arange(LOW_MIDI, HIGH_MIDI + 1) - 69) / 12)
    radii = np.rint(rate / hz / (2 ** (1 / 12) - 1) / 2).astype(int)
    offsets = np.arange(-radii[0], radii[0] + 1)
    kernels = []
    for freq, radius in zip(hz, radii):
        window = np.zeros(len(offsets))
        window[np.abs(offsets) <= radius] = np.hanning(2 * radius + 1)
        kernels.append(2 * window / window.sum() * np.exp(2j * np.pi * freq * offsets / rate))
    return rate, offsets, np.asarray(kernels, dtype=np.complex64)


def _contours(samples, rate, offset, bars, clock):
    wanted, offsets, kernels = _cqt_basis()
    mono = _resample(samples, rate, wanted)
    radius = int(offsets[-1])
    padded = np.pad(mono, radius)
    for bar in bars:
        a, z = bar['start_tick'], bar['end_tick']
        points = [round((clock.seconds(a + (z - a) * (i + .5) / (3 * SLICES)) - offset) * wanted)
                  for i in range(3 * SLICES)]
        centers = np.clip(points, 0, len(mono) - 1)
        frames = padded[centers[:, None] + offsets + radius]
        frames[(np.asarray(points) < 0) | (np.asarray(points) >= len(mono))] = 0
        # 三个取样窗合成一个时片。每个音高的窗长与其周期成正比。
        spectrum = np.einsum('ij,kj->ik', frames, kernels)
        power = (np.abs(spectrum) ** 2).reshape(SLICES, 3, SHAPE[0]).mean(axis=1)
        yield np.rint(np.clip(10 * np.log10(np.maximum(1e-12, power.T)), -96, 0)).astype(np.int8)


def _rms(samples, rate, offset, starts, ends):
    for a, z in zip(starts, ends):
        left = max(0, round((a - offset) * rate))
        right = min(len(samples), round((z - offset) * rate))
        yield round(min(0., _db(np.mean(np.square(samples[left:right]), dtype=np.float64), -96)), 2) if left < right else None


def probe_rows(obs):
    """Use the same family-specific candidate timing as the four-view resolver."""
    rows = {}
    for row in obs['events']:
        choices = list(_family_rows([row]))
        if choices:
            rows[row['id']] = max(choices, key=lambda r: (r['family'] == 'guitar',
                                                          r['family'] == row['family'], len(r['views'])))
    return rows


def _pair(a, b):
    delta, ioi = b['pitch'] - a['pitch'], b['start_us'] - a['start_us']
    gap = b['start_us'] - a['end_us']
    if (1 <= abs(delta) <= 4 and 30_000 <= ioi <= 320_000 and gap <= 90_000
            and (a['family'] == 'guitar' or b['family'] == 'guitar'
                 or len(a.get('candidates') or a['views']) >= 2 and len(b.get('candidates') or b['views']) >= 2)):
        return dict(from_id=a['id'], to_id=b['id'], from_pitch=a['pitch'], to_pitch=b['pitch'],
                    delta_pitch=delta, gap_us=gap, ioi_us=ioi)


class _TransitionSpectrum:
    rate = 12000
    hop = 8000
    nfft = 8192

    def __init__(self, samples, rate, offset):
        self.samples = _resample(samples, rate, self.rate)
        self.origin_us = round(offset * US)
        self.taper = np.hanning(1153)
        self.short_taper = np.hanning(193)

    def frame(self, time_us, taper):
        center = round((time_us - self.origin_us) * self.rate / US)
        start = center - len(taper) // 2
        indices = np.arange(start, start + len(taper))
        values = np.zeros(len(taper))
        valid = (indices >= 0) & (indices < len(self.samples))
        values[valid] = self.samples[indices[valid]]
        return values * taper

    @lru_cache(maxsize=384)
    def spectrum(self, frame):
        return (2 * np.abs(rfft(self.frame(frame * self.hop, self.taper), self.nfft)) / self.taper.sum()) ** 2

    def bands(self, time_us, start, stop, pitches):
        first = (time_us + start + self.hop - 1) // self.hop
        frames = range(first, (time_us + stop) // self.hop + 1)
        midi = np.asarray(pitches, dtype=float)
        harmonics = 440 * 2 ** ((midi[:, None] - 69) / 12) * np.arange(1, 5)
        bins = harmonics * self.nfft / self.rate
        valid = bins < self.nfft // 2
        bins = np.minimum(bins, self.nfft // 2 - 1)
        lo = bins.astype(int)
        fraction = bins - lo
        weights = valid * (.46, .27, .17, .10)
        power = np.array([self.spectrum(frame)[lo + d] for frame in frames for d in (0, 1)])
        return ((power[::2] * (1 - fraction) + power[1::2] * fraction) * weights).sum(axis=2)

    @lru_cache(maxsize=384)
    def transient(self, time_us):
        def power(t):
            spectrum = rfft(self.frame(t, self.short_taper))
            return float(np.mean(np.abs(spectrum[41:]) ** 2))  # 41 * 12000 / 193 > 2500 Hz
        baseline = sum(power(time_us - delay) for delay in (40_000, 32_000, 24_000)) / 3
        return max(0., max(power(time_us + delay) for delay in (0, 8_000, 16_000)) - baseline)


def _glide(spectrum, time, left, right):
    steps = 3 * abs(right - left)
    path = spectrum.bands(time, -45_000, 35_000, np.linspace(left, right, steps + 1))
    # A discrete jump has endpoint peaks. A slide also has a ridge that moves
    # through consecutive interior frames in the direction of the target.
    peak = path.argmax(axis=1)
    ridge = path[np.arange(len(path)), peak]
    runs = []
    run = []
    for i, bin_index in enumerate(peak):
        if not 0 < bin_index < steps or ridge[i] < max(1e-9, .12 * ridge.max()):
            run = []
            continue
        if run and not -1 <= bin_index - peak[run[-1]] <= 3:
            run = []
        if not run:
            runs.append(run)
        run.append(i)
    return min(1., max((2 * float(ridge[run].sum() / max(1e-12, ridge.sum()))
                        * min(1., max(0, peak[run[-1]] - peak[run[0]]) / max(1, steps - 2))
                        for run in runs if len(run) >= 2), default=0.))


def _measure_pairs(obs, mono, rate, offset):
    spectrum = _TransitionSpectrum(mono, rate, offset)
    rows = sorted(probe_rows(obs).values(), key=lambda r: (r['start_us'], r['id']))
    times = [r['start_us'] for r in rows]
    try:
        for a in rows:
            lo = bisect_left(times, a['start_us'] + 30_000)
            hi = bisect_right(times, a['start_us'] + 320_000)
            for b in rows[lo:hi]:
                if (pair := _pair(a, b)) is None:
                    continue
                time, p, q = b['start_us'], a['pitch'], b['pitch']
                if not offset <= time / US < offset + len(mono) / rate:
                    continue
                before = spectrum.bands(time, -60_000, -8_000, [p]).mean()
                after = spectrum.bands(time, 40_000, 100_000, [p]).mean()
                target, lower, upper = spectrum.bands(time, 8_000, 64_000, [q, q - 1.5, q + 1.5]).mean(axis=0)
                baseline = spectrum.bands(time, -96_000, -40_000, [q]).mean()
                values = (_db(before) - _db(after), _glide(spectrum, time, p, q),
                          min(99., spectrum.transient(time) / max(.0001, spectrum.transient(a['start_us']))),
                          _db(target), _db(target) - _db((lower + upper) / 2), _db(target) - _db(baseline))
                yield dict(pair, **{key: round(value, 3) for key, value in zip(PROBE_METRICS, values)})
    finally:
        spectrum.spectrum.cache_clear()
        spectrum.transient.cache_clear()


def _same_pitch_rows(obs):
    previous = {}
    for row in sorted(obs['events'], key=lambda r: (r['start_us'], r['id'])):
        for candidate in _family_rows([row]):
            family = candidate['family']
            if family not in ('guitar', 'piano'):
                continue
            key = family, candidate['pitch']
            time = candidate['start_us']
            prior = previous.get(key)
            if prior is not None and 20_000 <= time - prior <= 320_000:
                yield candidate
            previous[key] = time


def _measure_restarts(obs, mono, rate, offset):
    spectrum = _TransitionSpectrum(mono, rate, offset)
    taper = np.hanning(301)
    times = np.arange(len(taper)) / spectrum.rate
    for row in _same_pitch_rows(obs):
        time = row['start_us']
        if not offset <= time / US < offset + len(mono) / rate:
            continue
        fundamental = 440 * 2 ** ((row['pitch'] - 69) / 12)
        harmonics = np.arange(1, 5) * fundamental
        kernel = 2 * np.exp(2j * np.pi * harmonics[:, None] * times) / taper.sum()
        frames = [spectrum.frame(time + shift, taper) for shift in (-28_000, -18_000, -8_000, 6_000, 16_000, 26_000)]
        power = np.abs(np.asarray(frames) @ kernel.T) ** 2 @ np.array([.46, .27, .17, .10])
        before, after = _db(power[2]), _db(max(power[3:]))
        yield dict(id=row['id'], family=row['family'], start_us=time, band_db=round(after, 3),
                   rise_db=round(after - before, 3),
                   decaying=bool(np.all(power[1:] <= 1.08 * power[:-1])))


def _slice_times(clock, bar):
    a, z = bar['start_tick'], bar['end_tick']
    return [round(clock.seconds(a + (z - a) * i / SLICES) * US) for i in range(SLICES + 1)]


def _masking_ratio(levels):
    if levels['other_rms_db'] is None:
        return None
    other, backing, voice, drums = (10 ** (levels[k] / 10) if levels[k] is not None else 0.
                                    for k in ('other_rms_db', 'acc_rms_db', 'vocal_rms_db', 'drum_rms_db'))
    # The accompaniment stem contains bass and drums. Vocals are separated
    # already, so account for leakage at a fraction of the vocal stem power.
    mask = max(0., backing - other - drums) + drums + VOCAL_LEAKAGE_POWER * voice
    return round(mask / (mask + other), 4)


def _bar_metrics(row, halves):
    return dict(row, masking_ratio=_masking_ratio(row),
                halves=[dict(half, masking_ratio=_masking_ratio(half)) for half in halves])


def recalibrate_acoustic_v311(features):
    """Update an archived measurement from its stored stem levels."""
    if features['version'] != LEGACY_FEATURE_VERSION:
        return features
    return sealed(**{k: v for k, v in features.items() if k not in ('digest', 'version', 'bar_metrics')},
                  version=FEATURE_VERSION,
                  bar_metrics=[_bar_metrics(bar, bar['halves']) for bar in features['bar_metrics']])


def extract_acoustic_v311(vocal_project, shared, obs, source_dir=None, *, audio=None, pair_probes=None):
    """Measure bound WAVs or a mapping of stem to (samples, rate[, offset_seconds])."""
    clock = SongClock(vocal_project)
    bars = vocal_project['timing']['measure_timeline']
    spans = [(b['start_tick'], (b['start_tick'] + b['end_tick']) // 2, b['end_tick']) for b in bars]
    times = [(clock.seconds(x), clock.seconds(y)) for a, m, z in spans for x, y in ((a, z), (a, m), (m, z))]
    starts, ends = zip(*times) if times else ((), ())
    metrics = [{} for _ in times]
    contour, contour_status = None, 'missing_audio'
    probes = pair_probes
    restarts = []
    for stem, field in STEMS.items():
        track = audio.get(stem) if audio is not None else _source(shared, stem, source_dir)
        if track is None:
            levels = [None] * len(times)
        else:
            samples, rate, *offsets = track
            samples = np.asarray(samples, dtype=np.float32)
            offset = offsets[0] if offsets else 0.
            levels = list(_rms(samples, rate, offset, starts, ends))
            if stem == 'other' and len(samples) and bars:
                mono = _mono(samples) if samples.ndim == 2 else samples
                contour = pack_contours(list(_contours(mono, rate, offset, bars, clock)))
                contour_status = 'measured' if contour is not None else 'size_limit'
                if probes is None:
                    probes = list(_measure_pairs(obs, mono, rate, offset))
                restarts = list(_measure_restarts(obs, mono, rate, offset))
        for row, level in zip(metrics, levels):
            row[field] = level
    bar_metrics = [dict(_bar_metrics(metrics[3 * i], metrics[3 * i + 1:3 * i + 3]), measure=b['number'],
                        slice_edges_us=_slice_times(clock, b))
                   for i, b in enumerate(bars)]
    return sealed(version=FEATURE_VERSION, clock_digest=_digest(vocal_project['timing']),
                  observation_digest=obs.get('digest'), bar_cqt_db=contour, bar_cqt_status=contour_status,
                  bar_metrics=bar_metrics, same_pitch_restarts=sorted(restarts, key=lambda r: (r['id'], r['family'])),
                  pair_probes=sorted(probes or (), key=lambda r: (r['from_id'], r['to_id'])))


def reproject_acoustic_v311(vocal_project, shared, obs, saved, source_dir):
    """Rebuild bar measurements after an explicit change of score clock."""
    fresh = extract_acoustic_v311(vocal_project, shared, obs, source_dir)
    if fresh['bar_cqt_status'] != 'missing_audio':
        return fresh
    old = saved['bar_metrics']
    matrices = bar_contours(saved)
    edges = [t for row in old for t in row.get('slice_edges_us', [])[:-1]]
    old_end = old[-1].get('slice_edges_us', [0])[-1] if old else 0
    clock = SongClock(vocal_project)
    bars = vocal_project['timing']['measure_timeline']
    times = [_slice_times(clock, bar) for bar in bars]
    packed = None
    if (matrices and len(edges) == len(old) * SLICES and all(a < z for a, z in zip(edges, edges[1:]))
            and all(row['slice_edges_us'][-1] == nxt['slice_edges_us'][0] for row, nxt in zip(old, old[1:]))
            and times and edges[0] <= times[0][0] < times[-1][-1] <= old_end):
        joined = np.concatenate([matrices[row['measure']] for row in old], axis=1)
        packed = pack_contours([joined[:, [bisect_right(edges, (a + z) // 2) - 1 for a, z in zip(ts, ts[1:])]]
                                for ts in times])
    by_stem = defaultdict(list)
    if packed is not None:
        for row in old:
            ts = row['slice_edges_us']
            for a, z, half in zip((ts[0], ts[SLICES // 2]), (ts[SLICES // 2], ts[-1]), row['halves']):
                for field in STEMS.values():
                    if half[field] is not None:
                        by_stem[field].append((a, z, 10 ** (half[field] / 10)))

    def levels(a, z, existing):
        result = {}
        for field in STEMS.values():
            parts = [(min(z, stop) - max(a, start), p) for start, stop, p in by_stem[field] if a < stop and start < z]
            bound = existing[field]
            if bound is None and sum(length for length, _ in parts) == z - a and z > a:
                bound = round(_db(sum(length * p for length, p in parts) / (z - a), -96), 2)
            result[field] = bound
        return result

    metrics = []
    for row, ts in zip(fresh['bar_metrics'], times):
        a, m, z = ts[0], ts[SLICES // 2], ts[-1]
        halves = [levels(x, y, half) for x, y, half in zip((a, m), (m, z), row['halves'])]
        metrics.append(dict(_bar_metrics(levels(a, z, row), halves), measure=row['measure'], slice_edges_us=ts))
    return sealed(**{k: v for k, v in fresh.items() if k not in
                     ('digest', 'bar_cqt_db', 'bar_cqt_status', 'bar_metrics', 'pair_probes', 'same_pitch_restarts')},
                  bar_cqt_db=packed, bar_cqt_status='reprojected' if packed is not None else 'omitted',
                  bar_metrics=metrics, pair_probes=saved['pair_probes'],
                  same_pitch_restarts=saved.get('same_pitch_restarts', []))


def validate_acoustic_v311(features, obs, clock_digest, measures):
    check(features)
    try:
        if (features['version'] not in (FEATURE_VERSION, LEGACY_FEATURE_VERSION) or features['clock_digest'] != clock_digest
                or features['observation_digest'] != obs.get('digest')
                or [m['measure'] for m in features['bar_metrics']] != list(measures)):
            raise ValueError('协议 8 声学特征与拍轴或四视图观测不符')
        status = features['bar_cqt_status']
        if (status not in ('missing_audio', 'size_limit', 'omitted', *MATRIX_STATUSES)
                or (status in MATRIX_STATUSES) != (features['bar_cqt_db'] is not None)):
            raise ValueError('协议 8 小节频谱与采集状态不符')
        bar_contours(features)
        for bar in features['bar_metrics']:
            edges = bar.get('slice_edges_us')
            if edges is not None and (len(edges) != SLICES + 1 or any(type(t) is not int for t in edges)
                                      or any(a >= z for a, z in zip(edges, edges[1:]))):
                raise ValueError('协议 8 小节频谱源时间无效')
            if len(bar['halves']) != 2:
                raise ValueError('协议 8 声学特征缺少半小节能量')
            for row in [bar, *bar['halves']]:
                masking = row['masking_ratio']
                if (any(row[k] is not None and not -96 <= row[k] <= 0 for k in STEMS.values())
                        or masking is not None and not 0 <= masking <= 1
                        or features['version'] == FEATURE_VERSION and masking != _masking_ratio(row)):
                    raise ValueError('协议 8 小节能量数值无效')
        refs = probe_rows(obs)
        previous = None
        for p in features['pair_probes']:
            key = p['from_id'], p['to_id']
            expected = _pair(refs[key[0]], refs[key[1]])
            if (not expected or any(p[k] != v for k, v in expected.items())
                    or (previous is not None and key <= previous)
                    or any(not isfinite(p[k]) for k in PROBE_METRICS)
                    or not 0 <= p['glide_score'] <= 1 or p['pluck_transient_ratio'] < 0):
                raise ValueError('协议 8 连音探针无效')
            previous = key
        possible = {(r['id'], r['family']): r['start_us'] for r in _same_pitch_rows(obs)}
        previous = None
        for row in features.get('same_pitch_restarts', ()):
            key = row['id'], row['family']
            if (possible[key] != row['start_us'] or previous is not None and key <= previous
                    or type(row['decaying']) is not bool or not isfinite(row['rise_db'])
                    or not -120 <= row['band_db'] <= 6):
                raise ValueError('协议 8 同音重起探针无效')
            previous = key
    except (KeyError, TypeError, zlib.error) as exc:
        raise ValueError('协议 8 声学特征不完整') from exc
