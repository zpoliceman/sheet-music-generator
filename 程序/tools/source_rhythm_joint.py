"""Source-only joint drum/vocal pulse and four-beat grouping, versioned for replay."""
from copy import deepcopy
from pathlib import Path
from functools import lru_cache
import json
import math
import numpy as np
from scipy.signal import find_peaks
from scipy.special import expit
from scipy.ndimage import gaussian_filter1d
from score_export import read_json, save_json, sha256, TempoMap, PPQ
from source_meter_selection import fingerprint

POLICY = {'version': 1, 'scope': 'joint_source_rhythm_not_manual_music_acceptance',
          'window_beats': 24, 'minimum_window_beats': 8, 'phase_margin': .06,
          'unit_margin': .035, 'minimum_model_pulse_support': .45,
          'source_model_weights': {'mix': .45, 'drums': .30, 'vocals': .25},
          'acoustic_phase_weight': .15, 'local_phase_disagreement_preserves_pulses': True,
          'observed_subdivisions': [1, 2, 3, 4], 'lyrics_or_song_names_in_predictor': False,
          'generated_notes_in_predictor': False, 'normal_publication_allowed': False}


POLICY_V1 = deepcopy(POLICY)
POLICY = {**deepcopy(POLICY_V1), 'version': 2, 'unit_phase_weight': .15,
          'unit_model_peak_probability': .5, 'unit_model_peak_distance_seconds': .14,
          'unit_peak_tolerance_seconds': .07, 'minimum_model_grid_f1': .65,
          'unit_uses_precision_and_recall': True, 'previous_qualified_unit_retained': True}


POLICY_V2 = deepcopy(POLICY)
POLICY = {**deepcopy(POLICY_V2), 'version': 3, 'meter_hypothesis_version': 1,
          'ambiguous_meter_blocks_review_projection': True}


POLICY_V3 = deepcopy(POLICY)
POLICY = {**POLICY_V3, 'version': 4, 'meter_hypothesis_version': 2}


POLICY_V4 = deepcopy(POLICY)
POLICY = {**POLICY_V4, 'version': 5, 'triple_downbeat_coverage': True}

POLICY_V5 = deepcopy(POLICY)
POLICY_V6 = {**deepcopy(POLICY_V5), 'version': 6, 'grouping_version': 4,
             'preserve_short_bars': True, 'regroup_on_local_half_bar_conflict': True}
POLICY = POLICY_V6


def supported_policy(value):
    return value in (POLICY_V1, POLICY_V2, POLICY_V3, POLICY_V4, POLICY_V5, POLICY_V6)


def normalize(values):
    values = np.maximum(0., np.asarray(values, float))
    return np.clip(values / max(1e-9, float(np.percentile(values, 90))), 0., 3.)


def prepare_observations(binding, parent, folder):
    """Package unquantized observations; the predictor receives numeric arrays only."""
    from source_timing_evidence import read_source_model
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=False)
    with np.load(Path(parent['evidence_path']).with_suffix('.npz'), allow_pickle=False) as stored:
        raw = {k: stored[k].copy() for k in stored.files}
    meta = read_json(parent['evidence_path'])
    arrays = {k: raw[k] for k in ('beats', 'downbeats', 'beat_logits', 'downbeat_logits')}
    models = {}
    for role in ('drums', 'vocals'):
        if role not in binding['sources']:
            continue
        model, proof = read_source_model(binding['sources'][role], folder / 'models' / role)
        arrays.update({role + '_model_' + k: model[k] for k in ('beat_logits', 'downbeat_logits')})
        arrays[role + '_model_offset_seconds'] = np.array([binding['sources'][role].get('offset_seconds', 0.)])
        models[role] = proof
    tracks = []
    for item in meta['tracks']:
        role, prefix = item['role'], item['prefix']
        if role not in ('drums', 'vocals', 'bass', 'accompaniment'):
            continue
        fields = ('times', 'rms', 'onset_low', 'onset_high', 'novelty')
        arrays.update({role + '_' + k: raw[prefix + '_' + k] for k in fields})
        tracks.append(role)
    # Observed phone times originate in model output, never in a beat answer or an old score.
    original = read_json(binding['vocal_project'])
    lyric_path = original.get('inputs', {}).get('lyrics_path')
    phonemes = []
    if lyric_path:
        if sha256(lyric_path) != original['inputs']['lyrics_sha256']:
            raise ValueError('人声原音素来源已变化。')
        text = read_json(lyric_path)
        if text.get('source', {}).get('sha256') not in (None, binding['sources']['vocals']['sha256']):
            raise ValueError('音素与原唱分轨来源不同。')
        for char in text.get('characters', []):
            for phone in char.get('phonemes', []):
                if phone.get('role') == 'nucleus' and not phone.get('skipped'):
                    a, b = phone['start_seconds'], phone['end_seconds']
                    if math.isfinite(a) and math.isfinite(b) and 0 <= a < b <= binding['duration_seconds'] + .1:
                        phonemes.append((a, b))
    arrays['vocal_nuclei'] = np.array(phonemes, float).reshape(-1, 2)
    archive = folder / 'observations.npz'
    np.savez_compressed(archive, **arrays)
    evidence = {'version': 1, 'array_sha256': sha256(archive), 'tracks': tracks,
                'duration_seconds': binding['duration_seconds'], 'mix_sha256': binding['sources']['mix']['sha256'],
                'model_provenance': models, 'source_fingerprints': parent['source_fingerprints'],
                'numeric_phones_source_sha256': original.get('inputs', {}).get('lyrics_sha256'),
                'human_answers_read': False, 'score_timing_read': False}
    save_json(folder / 'observations.json', evidence)
    return evidence, arrays


def sample(times, values, at, radius=0.045):
    times, values, at = np.asarray(times), np.asarray(values), np.asarray(at)
    if len(times) == 0:
        return np.zeros(len(at))
    if radius:
        dt = float(np.median(np.diff(times)))
        from scipy.ndimage import maximum_filter1d
        values = maximum_filter1d(values, size=max(1, round(radius * 2 / dt) | 1))
    return np.interp(at, times, values, left=0., right=0.)


def track_profile(arrays, role, seconds, divisions=4):
    key = role + '_times'
    if key not in arrays:
        return None
    positions = np.arange(0, len(seconds) - 1, 1 / divisions)
    at = np.interp(positions, np.arange(len(seconds)), seconds)
    result = {'positions': positions}
    for field in ('rms', 'onset_low', 'onset_high', 'novelty'):
        result[field] = sample(arrays[key], arrays[role + '_' + field], at, .025)
    return result


def model_phase(arrays, role, seconds, labels, use):
    prefix = '' if role == 'mix' else role + '_model_'
    if prefix + 'beat_logits' not in arrays:
        return {'score': 0., 'quality': 0., 'phase_means': [0.] * 4}
    bp = expit(np.asarray(arrays[prefix + 'beat_logits']).reshape(-1))
    dp = np.minimum(bp, expit(np.asarray(arrays[prefix + 'downbeat_logits']).reshape(-1)))
    offset = float(arrays.get(role + '_model_offset_seconds', np.array([0.]))[0])
    times = np.arange(len(bp)) / 50. + offset
    b = sample(times, bp, seconds)
    d = sample(times, dp, seconds)
    active = use.copy()
    if role != 'mix':
        energy = sample(arrays[role + '_times'], arrays[role + '_rms'], seconds)
        active &= energy >= max(1e-9, float(np.percentile(arrays[role + '_rms'], 85)) * .06)
    phase = [float(np.mean(d[active & (labels == k)])) if np.any(active & (labels == k)) else 0. for k in range(4)]
    quality = float(np.mean(b[active])) if active.sum() >= 4 else 0.
    score = phase[0] - max(phase[1:])
    return {'score': score, 'quality': quality, 'phase_means': phase, 'observed_pulses': int(active.sum())}


def acoustic_phase(arrays, seconds, labels, use):
    """Acoustic accents are soft support, allowing rests, backbeats and syncopation."""
    scores = {}
    drum = track_profile(arrays, 'drums', seconds)
    if drum is not None:
        indices = np.floor(drum['positions']).astype(int)
        quarters = np.isclose(drum['positions'] % 1, 0)
        take = use[indices] & quarters
        lo = drum['onset_low']
        hi = drum['onset_high']
        pos = labels[indices]
        profile = [float(np.mean(lo[take & (pos == k)])) if np.any(take & (pos == k)) else 0. for k in range(4)]
        norm = max(.1, sum(profile))
        first = (profile[0] - profile[2]) / norm
        # A conventional 2/4 backbeat distinguishes odd/even, not first/third alone.
        high = [float(np.mean(hi[take & (pos == k)])) if np.any(take & (pos == k)) else 0. for k in range(4)]
        back = (high[1] + high[3] - high[0] - high[2]) / max(.1, sum(high))
        scores['drums'] = {'score': float(np.clip(.6 * first + .4 * back, -1, 1)), 'low_by_beat': profile, 'high_by_beat': high}
    if 'vocals_times' in arrays:
        nuclei = arrays['vocal_nuclei']
        at = nuclei[:, 0] if len(nuclei) else np.array([])
        if not len(at):
            energy = arrays['vocals_rms']
            attack = normalize(arrays['vocals_onset_low'] + arrays['vocals_onset_high'])
            peaks, _ = find_peaks(attack, prominence=.3, distance=max(1, round(.1 / np.median(np.diff(arrays['vocals_times'])))))
            at = arrays['vocals_times'][peaks]
            durations = np.full(len(at), .15)
        else:
            durations = nuclei[:, 1] - nuclei[:, 0]
        if len(at):
            quarter = np.interp(at, seconds, np.arange(len(seconds)))
            nearest = np.rint(quarter).astype(int).clip(0, len(seconds) - 1)
            selected = use[nearest] & (abs(quarter - nearest) <= .28)
            energy = sample(arrays['vocals_times'], arrays['vocals_rms'], at + np.minimum(durations / 2, .06), .025)
            growth = np.maximum(0., np.diff(arrays['vocals_rms'], prepend=arrays['vocals_rms'][:1]))
            attack = sample(arrays['vocals_times'], normalize(growth), at, .07)
            accents = normalize(energy) * (.75 + .25 * normalize(durations)) + .25 * attack
            mass = [float(accents[selected & (labels[nearest] == k)].sum()) for k in range(4)]
            # No syllable is forced onto beat 1; this weak hierarchy cannot override reliable source timing.
            value = (mass[0] + .5 * mass[2] - .75 * (mass[1] + mass[3])) / max(.1, sum(mass))
            scores['vocals'] = {'score': float(value), 'accent_by_beat': mass, 'observed_syllables': int(selected.sum())}
    return scores


def phase_window(arrays, seconds, base_labels, first, last, rotation, policy=None):
    policy = policy or POLICY
    labels = (base_labels + rotation) % 4
    use = np.arange(len(seconds)) >= first
    use &= np.arange(len(seconds)) < last
    models = {role: model_phase(arrays, role, seconds, labels, use) for role in ('mix', 'drums', 'vocals')}
    weights = {role: policy['source_model_weights'][role] * row['quality'] for role, row in models.items()}
    model = sum(weights[r] * models[r]['score'] for r in models) / max(.01, sum(weights.values()))
    acoustic = acoustic_phase(arrays, seconds, labels, use)
    raw = float(np.mean([row['score'] for row in acoustic.values()])) if acoustic else 0.
    blend = policy['acoustic_phase_weight']
    return {'rotation': rotation, 'score': (1 - blend) * model + blend * raw, 'models': models,
            'acoustic': acoustic, 'available_source_weight': sum(weights.values())}


def subdivisions(arrays, seconds, policy=None):
    policy = policy or POLICY
    result = {}
    for role in ('drums', 'vocals'):
        if role + '_times' not in arrays:
            continue
        envelope = normalize(arrays[role + '_onset_low'] + arrays[role + '_onset_high'])
        times = arrays[role + '_times']
        peaks, _ = find_peaks(envelope, prominence=.3, distance=max(1, round(.065 / np.median(np.diff(times)))))
        at, strength = times[peaks], envelope[peaks]
        q = np.interp(at, seconds, np.arange(len(seconds)))
        scores = {}
        for divisions in policy['observed_subdivisions']:
            distance = abs(q * divisions - np.rint(q * divisions)) / divisions
            scores[str(divisions)] = float(strength[distance <= min(.09, .25 / divisions)].sum() / max(.01, strength.sum()))
        result[role] = {'event_count': len(peaks), 'grid_support': scores,
                        'interpretation': 'subdivision_support_not_every_hit_is_a_beat'}
    return result


def validate_observations(parent, arrays):
    """Reject corrupt source observations before they can become a provisional clock."""
    for name in ('beats', 'downbeats', 'beat_logits', 'downbeat_logits'):
        value = np.asarray(arrays[name])
        if value.ndim != 1 or not np.isfinite(value).all():
            raise ValueError('原声节拍观察包含非有限数值或错误维度：' + name)
    if len(arrays['beat_logits']) < 2 or len(arrays['beat_logits']) != len(arrays['downbeat_logits']):
        raise ValueError('原声拍点与首拍模型长度不同或不足。')
    for name in ('beats', 'downbeats'):
        if np.any(np.diff(arrays[name]) <= 0):
            raise ValueError('原声模型拍点逆序：' + name)
    for role in ('drums', 'vocals', 'bass', 'accompaniment'):
        if role + '_times' not in arrays:
            continue
        times = np.asarray(arrays[role + '_times'])
        if times.ndim != 1 or len(times) < 2 or not np.isfinite(times).all() or np.any(np.diff(times) <= 0):
            raise ValueError('原声分轨时间轴无效：' + role)
        for field in ('rms', 'onset_low', 'onset_high', 'novelty'):
            value = np.asarray(arrays[role + '_' + field])
            if value.shape != times.shape or not np.isfinite(value).all():
                raise ValueError('原声分轨特征的长度或数值无效：' + role + '/' + field)
        if role + '_model_beat_logits' in arrays:
            beat = np.asarray(arrays[role + '_model_beat_logits'])
            down = np.asarray(arrays[role + '_model_downbeat_logits'])
            offset = np.asarray(arrays[role + '_model_offset_seconds'])
            if (beat.ndim != 1 or len(beat) < 2 or down.shape != beat.shape or offset.shape != (1,)
                    or not all(np.isfinite(x).all() for x in (beat, down, offset))):
                raise ValueError('分轨节拍模型维度、偏移或数值无效：' + role)
    phones = np.asarray(arrays['vocal_nuclei'])
    if phones.ndim != 2 or phones.shape[1] != 2 or not np.isfinite(phones).all() or np.any(phones[:, 0] < 0) or np.any(phones[:, 1] <= phones[:, 0]):
        raise ValueError('原声元音的数值区间无效。')
    candidates = parent['result']['candidates']
    identities = [c['candidate_index'] for c in candidates]
    if not candidates or len(identities) != len(set(identities)) or parent['result']['selected_candidate_index'] not in identities:
        raise ValueError('联合拍单位候选缺失、重复或选择无效。')
    for candidate in candidates:
        beats = candidate['clock']['beats']
        if any(not math.isfinite(b['seconds']) or b['beat'] not in (1, 2, 3, 4) for b in beats):
            raise ValueError('联合拍序候选的拍秒或拍号无效。')


def pulse_grid_support(arrays, seconds, policy):
    views = {}
    tolerance = policy['unit_peak_tolerance_seconds']
    for role in ('mix', 'drums', 'vocals'):
        prefix = '' if role == 'mix' else role + '_model_'
        if prefix + 'beat_logits' not in arrays:
            continue
        probability = expit(np.asarray(arrays[prefix + 'beat_logits']).reshape(-1))
        offset = float(arrays.get(role + '_model_offset_seconds', np.array([0.]))[0])
        times = np.arange(len(probability)) / 50. + offset
        peaks, _ = find_peaks(probability, height=policy['unit_model_peak_probability'],
                             distance=max(1, round(policy['unit_model_peak_distance_seconds'] * 50)))
        at, mass = times[peaks], probability[peaks]
        take = (at >= seconds[0] - tolerance) & (at <= seconds[-1] + tolerance)
        active = np.ones(len(seconds), bool)
        if role != 'mix':
            floor = max(1e-9, float(np.percentile(arrays[role + '_rms'], 85)) * .06)
            take &= sample(arrays[role + '_times'], arrays[role + '_rms'], at) >= floor
            active &= sample(arrays[role + '_times'], arrays[role + '_rms'], seconds) >= floor
        indices = np.searchsorted(seconds, at).clip(0, len(seconds) - 1)
        distance = np.minimum(abs(at - seconds[indices]), abs(at - seconds[(indices - 1).clip(0, len(seconds) - 1)]))
        precision = float(np.mean(sample(times, probability, seconds)[active])) if active.sum() >= 4 else 0.
        recall = float(mass[take & (distance <= tolerance)].sum() / max(1e-9, mass[take].sum())) if take.sum() >= 4 else 0.
        f1 = 2 * precision * recall / max(1e-9, precision + recall)
        views[role] = {'precision_support': precision, 'recall_support': recall, 'f1_support': f1,
                       'model_peak_count': int(take.sum()), 'quality_weight': precision if take.sum() >= 4 else 0.}
    weights = {r: policy['source_model_weights'][r] * v['quality_weight'] for r, v in views.items()}
    value = sum(weights[r] * v['f1_support'] for r, v in views.items()) / max(1e-9, sum(weights.values()))
    return {'weighted_f1_support': value, 'views': views, 'scope': 'model_grid_consistency_not_accuracy_probability'}


def decide_joint(parent, arrays, policy=None):
    """Only anonymous source observations enter this decision, never lyrics or reference answers."""
    policy = POLICY if policy is None else policy
    if not supported_policy(policy):
        raise ValueError('未知联合节拍策略。')
    if policy in (POLICY_V1, POLICY_V2):
        return _joint_phases(parent, arrays, policy)
    from source_meter_hypotheses import apply_comparison
    tracks = None
    if policy.get('triple_downbeat_coverage'):
        from first_generation_meter import evidence_tracks
        path = Path(parent['evidence_path'])
        if sha256(path) != parent['evidence_sha256'] or sha256(path.with_suffix('.npz')) != parent['evidence_array_sha256']:
            raise ValueError('分段覆盖所需的原声证据已改变')
        with np.load(path.with_suffix('.npz'), allow_pickle=False) as raw:
            tracks = evidence_tracks(read_json(path), raw)
    # v3 至 v5 仍在第二版相位决定完成后比较三拍与四拍。
    result = _joint_phases(parent, arrays, policy if policy == POLICY_V6 else POLICY_V2, tracks)
    result['joint_rhythm']['policy'] = deepcopy(policy)
    return apply_comparison(result, arrays, policy['meter_hypothesis_version'],
                            coverage_tracks=tracks, legacy=not policy.get('triple_downbeat_coverage'))


def _phase_scores(arrays, seconds, labels, policy):
    windows = []
    for first in range(0, len(seconds), policy['window_beats']):
        last = min(len(seconds), first + policy['window_beats'])
        if last - first < policy['minimum_window_beats']:
            continue
        options = [phase_window(arrays, seconds, labels, first, last, j, policy) for j in range(4)]
        windows.append({'start_index': first, 'end_index': last, 'start_seconds': float(seconds[first]),
                        'end_seconds': float(seconds[last - 1]), 'options': options})
    total = [sum(w['options'][j]['score'] * (w['end_index'] - w['start_index']) for w in windows) /
             max(1, sum(w['end_index'] - w['start_index'] for w in windows)) for j in range(4)]
    return windows, total


def _half_bar_conflict(windows, rotation, margin):
    opposite = (rotation + 2) % 4
    for window in windows:
        options = window['options']
        best = max(options, key=lambda row: row['score'])
        if best['rotation'] == opposite and best['score'] - options[rotation]['score'] >= margin:
            return True
    return False


def _regrouped_coverage(previous, beats, arrays, tracks):
    # 更新分组影响的窗口。已经由首尾补证解决的范围及独立的尾部问题继续沿用。
    from first_generation_meter import _coverage
    coverage = deepcopy(previous)
    fresh = _coverage(beats, arrays, tracks, coverage['full_audio_duration_seconds'])
    outstanding = {r['start_seconds'] for r in coverage['issues'] if r['kind'] == 'source_window_unresolved'}
    resolved = {w['start_seconds'] for w in coverage['windows'] if w['issues']} - outstanding
    coverage['windows'] = fresh['windows']
    coverage['issues'] = [r for r in fresh['issues'] if r['kind'] == 'source_window_unresolved'
                          and r['start_seconds'] not in resolved] + [
                              r for r in coverage['issues'] if r['kind'] != 'source_window_unresolved']
    coverage['status'] = 'needs_review' if coverage['issues'] else 'supported'
    return coverage


def _joint_phases(parent, arrays, policy, tracks=None):
    validate_observations(parent, arrays)
    previous = parent['result']
    candidates = []
    regrouped = {}
    for candidate in previous['candidates']:
        seconds = np.array([b['seconds'] for b in candidate['clock']['beats']], float)
        labels = np.array([b['beat'] - 1 for b in candidate['clock']['beats']], int)
        if len(seconds) < 16 or np.any(np.diff(seconds) <= 0):
            raise ValueError('联合拍序候选不足或逆序。')
        windows, total = _phase_scores(arrays, seconds, labels, policy)
        # 只用局部反相触发复核。真正切分仍须通过两端声学证据、三小节上下文和路径代价。
        short = policy.get('preserve_short_bars') and np.any((labels[:-1] == 1) & (labels[1:] == 0))
        if (policy.get('regroup_on_local_half_bar_conflict') and not short
                and _half_bar_conflict(windows, int(np.argmax(total)), policy['phase_margin'])):
            from source_meter_bar_groups import group_fixed_pulses
            grouping = group_fixed_pulses(seconds, arrays, tracks, version=policy['grouping_version'])
            if grouping['short_bars'] and grouping['status'] == 'supported':
                regrouped[candidate['candidate_index']] = grouping
                labels = np.array([b['beat'] - 1 for b in grouping['beats']], int)
                windows, total = _phase_scores(arrays, seconds, labels, policy)
                short = True
        rank = sorted(range(4), key=lambda j: (-total[j], j))
        if short:
            # 旋转仅作反证。保留第 2 拍到第 1 拍的实际边界，分差仍与最强的其他相位比较。
            rank = [0] + [j for j in rank if j != 0]
        rotation = rank[0]
        bp = expit(np.asarray(arrays['beat_logits']).reshape(-1))
        pulse = float(np.mean(sample(np.arange(len(bp)) / 50., bp, seconds)))
        # Keep the previous separately qualified unit when available, without treating its phase veto as a tempo veto.
        selected_level = previous['notation_level']['status'] == 'selected' and candidate['candidate_index'] == previous['selected_candidate_index']
        eligible = selected_level or candidate.get('qualification', {}).get('eligible', False)
        grid = pulse_grid_support(arrays, seconds, policy) if policy['version'] >= 2 else None
        candidates.append({'candidate_index': candidate['candidate_index'], 'rotation': rotation, 'phase_scores': total,
            'phase_margin': total[rank[0]] - total[rank[1]], 'windows': windows, 'pulse_support': pulse,
            'unit_eligible': eligible if grid is None else grid['weighted_f1_support'] >= policy['minimum_model_grid_f1'],
            'unit_score': pulse if grid is None else (1-policy['unit_phase_weight']) * grid['weighted_f1_support'] + policy['unit_phase_weight'] * max(0., total[rank[0]]),
            'subdivisions': subdivisions(arrays, seconds, policy), **({'unit_grid_evidence': grid} if grid is not None else {})})
    prior_index = previous['selected_candidate_index']
    if previous['notation_level']['status'] == 'selected':
        chosen = next(c for c in candidates if c['candidate_index'] == prior_index)
    else:
        chosen = max(candidates, key=lambda c: (c['unit_eligible'], c['unit_score']))
    original = next(c for c in previous['candidates'] if c['candidate_index'] == chosen['candidate_index'])
    clock = deepcopy(original['clock'])
    coverage = previous['coverage']
    grouping = regrouped.get(chosen['candidate_index'])
    if grouping:
        for beat, revised in zip(clock['beats'], grouping['beats'], strict=True):
            beat['beat'] = revised['beat']
        coverage = _regrouped_coverage(coverage, clock['beats'], arrays, tracks)
    elif chosen['rotation']:
        clock['beats'] = [dict(b, beat=(b['beat'] - 1 + chosen['rotation']) % 4 + 1) for b in clock['beats']]
    local = []
    for w in chosen['windows']:
        options = sorted(w['options'], key=lambda row: -row['score'])
        current = w['options'][chosen['rotation']]
        gap = current['score'] - max(o['score'] for o in options if o['rotation'] != chosen['rotation'])
        if gap < policy['phase_margin']:
            local.append({'kind': 'local_joint_bar_phase_needs_review', 'start_seconds': w['start_seconds'],
                          'end_seconds': w['end_seconds'], 'margin': gap,
                          'pulse_times_retained': True, 'best_local_rotation': options[0]['rotation']})
    unit = deepcopy(previous['notation_level'])
    if unit['status'] != 'selected':
        alternative = max((c['unit_score'] for c in candidates if c is not chosen), default=0.)
        if chosen['unit_eligible'] and chosen['pulse_support'] >= policy['minimum_model_pulse_support'] and chosen['unit_score'] - alternative >= policy['unit_margin']:
            unit = {'status': 'selected', 'bpm': original['bpm'], 'issues': [], 'basis': 'joint_original_pulse_support' if policy['version'] == 1 else 'joint_source_grid_precision_recall_and_phase'}
    issues = ([] if unit['status'] == 'selected' else [{'kind': 'joint_pulse_unit_needs_review'}]) + local
    if chosen['phase_margin'] < policy['phase_margin']:
        issues.append({'kind': 'joint_whole_song_bar_phase_needs_review', 'margin': chosen['phase_margin']})
    issues.extend(deepcopy(coverage['issues']))
    result = deepcopy(previous)
    result.update(status='passed' if not issues else 'needs_review', issues=issues,
                  notation_level=unit, selected_candidate_index=chosen['candidate_index'],
                  effective_source_clock=clock, downstream_timing_revision_allowed=not issues,
                  review_clock_available=True, normal_publication_allowed=False,
                  bar_first_beat={'status': 'selected' if not local and chosen['phase_margin'] >= policy['phase_margin'] else 'needs_review',
                                  'issues': deepcopy(local), 'whole_song_margin': chosen['phase_margin']},
                  joint_rhythm={'policy': deepcopy(policy), 'candidates': candidates,
                                'chosen_rotation': chosen['rotation'], 'legacy_issues_retained_for_audit': deepcopy(previous['issues']),
                                'continuous_pulse_times_changed': False,
                                'drum_and_vocal_models_are_correlated_views': True,
                                'model_scores_are_not_accuracy_probabilities': True})
    if policy.get('preserve_short_bars'):
        if grouping:
            result['coverage'] = coverage
            result['joint_rhythm']['regrouping'] = grouping
        # 旧候选有时只在拍点上保存了边界。以实际输出为准，沿用能匹配的端点证据。
        source = grouping or original.get('grouping', {})
        evidence = {bar['end_index']: bar for bar in source.get('short_bars', [])}
        beats = clock['beats']
        result['bar_first_beat']['local_short_bars'] = [
            deepcopy(evidence[i]) if i in evidence else
            dict(start_index=i - 2, end_index=i, start_seconds=beats[i - 2]['seconds'], end_seconds=beats[i]['seconds'])
            for i in range(2, len(beats))
            if (beats[i - 2]['beat'], beats[i - 1]['beat'], beats[i]['beat']) == (1, 2, 1)]
    return result



def replay_parent(path, binding):
    from first_generation_source import read_bound_evidence, replay_initial_decision
    path = Path(path)
    bound = read_json(path)
    read_bound_evidence(bound['evidence_path'], binding)
    if bound['version'] == 4:
        from first_generation_content import replay_content
        return replay_content(path, binding)
    if bound['version'] == 3:
        from first_generation_resolution import replay_resolution
        return replay_resolution(path, binding)
    if bound['version'] == 2:
        from first_generation_tail import replay_tail_decision
        return replay_tail_decision(path, binding)
    return replay_initial_decision(path, binding)


def make_joint_bound(parent_path, parent, evidence_path, result):
    bound = deepcopy(parent)
    bound.update(version=5, scope='joint_source_clock_with_local_review_not_whole_music_acceptance', result=result,
        joint_provenance={'policy': deepcopy(result['joint_rhythm']['policy']), 'parent_path': str(Path(parent_path).resolve()),
            'parent_sha256': sha256(parent_path), 'observations_path': str(Path(evidence_path).resolve()),
            'observations_sha256': sha256(evidence_path),
            'observations_array_sha256': sha256(Path(evidence_path).with_suffix('.npz'))})
    return bound


def verified_observations(bound, binding):
    proof = bound['joint_provenance']
    path = Path(proof['observations_path'])
    if sha256(path) != proof['observations_sha256'] or sha256(path.with_suffix('.npz')) != proof['observations_array_sha256']:
        raise ValueError('联合节拍的原声观察被改动。')
    meta = read_json(path)
    if meta['source_fingerprints'] != {k: s['sha256'] for k, s in binding['sources'].items()}:
        raise ValueError('联合节拍原轨来源不同。')
    with np.load(path.with_suffix('.npz'), allow_pickle=False) as stored:
        arrays = {k: stored[k].copy() for k in stored.files}
    from first_generation_source import read_bound_evidence
    _, raw = read_bound_evidence(bound['evidence_path'], binding)
    old_meta = read_json(bound['evidence_path'])
    for k in ('beats', 'downbeats', 'beat_logits', 'downbeat_logits'):
        if not np.array_equal(arrays[k], raw[k]):
            raise ValueError('联合节拍的基础模型观察与来源不同。')
    for track in old_meta['tracks']:
        role, prefix = track['role'], track['prefix']
        if role not in meta['tracks']:
            continue
        for field in ('times', 'rms', 'onset_low', 'onset_high', 'novelty'):
            if not np.array_equal(arrays[role + '_' + field], raw[prefix + '_' + field]):
                raise ValueError('联合节拍的实际原声特征不同。')
    from source_timing_evidence import read_source_model
    for role, source_proof in meta['model_provenance'].items():
        p = Path(source_proof['metadata'])
        if sha256(p) != source_proof['metadata_sha256']:
            raise ValueError('分轨节拍模型记录被修改。')
        model, _ = read_source_model(binding['sources'][role], p.parent, p)
        if not np.array_equal(arrays[role + '_model_offset_seconds'], np.array([binding['sources'][role].get('offset_seconds', 0.)])):
            raise ValueError('分轨模型时间偏移不同。')
        for field in ('beat_logits', 'downbeat_logits'):
            if not np.array_equal(arrays[role + '_model_' + field], model[field]):
                raise ValueError('分轨模型激活与原始候选不同。')
    original = read_json(binding['vocal_project'])
    source = original.get('inputs', {})
    nuclei = []
    if source.get('lyrics_path'):
        if sha256(source['lyrics_path']) != source['lyrics_sha256']:
            raise ValueError('原音素文件改变。')
        for char in read_json(source['lyrics_path']).get('characters', []):
            for phone in char.get('phonemes', []):
                if phone.get('role') == 'nucleus' and not phone.get('skipped'):
                    a, b = phone['start_seconds'], phone['end_seconds']
                    if math.isfinite(a) and math.isfinite(b) and 0 <= a < b <= binding['duration_seconds'] + .1:
                        nuclei.append((a, b))
    if not np.array_equal(arrays['vocal_nuclei'], np.array(nuclei, float).reshape(-1, 2)):
        raise ValueError('人声元音观察与原模型文件不同。')
    return arrays


def same_replay_value(actual, stored):
    """Compare derived scores across math libraries and keep discrete decisions exact."""
    if type(actual) is not type(stored):
        return False
    if actual == stored:
        return True
    if isinstance(actual, float):
        return math.isclose(actual, stored, rel_tol=0., abs_tol=8e-15)
    if isinstance(actual, dict):
        return actual.keys() == stored.keys() and all(same_replay_value(value, stored[key]) for key, value in actual.items())
    if isinstance(actual, list):
        return len(actual) == len(stored) and all(same_replay_value(a, b) for a, b in zip(actual, stored))
    return False


@lru_cache(maxsize=6)
def _replay_joint(path, expected, binding_json, policy_sha):
    binding = json.loads(binding_json)
    bound = read_json(path)
    proof = bound['joint_provenance']
    parent = replay_parent(proof['parent_path'], binding)
    arrays = verified_observations(bound, binding)
    actual = make_joint_bound(proof['parent_path'], parent, proof['observations_path'], decide_joint(parent, arrays, policy=proof['policy']))
    if sha256(path) != expected or not same_replay_value(actual, bound):
        raise ValueError('联合拍序不能从原声和版本策略重建。')
    return bound


def replay_joint_decision(path, binding):
    path = Path(path).resolve()
    bound = read_json(path)
    proof = bound['joint_provenance']
    if bound.get('version') != 5 or not supported_policy(proof['policy']) or sha256(proof['parent_path']) != proof['parent_sha256']:
        raise ValueError('联合节拍的版本、策略或父决定不同。')
    # Always validate dependencies before consulting the deterministic replay cache.
    verified_observations(bound, binding)
    return deepcopy(_replay_joint(str(path), sha256(path), json.dumps(binding, sort_keys=True, ensure_ascii=False), fingerprint(proof['policy'])))


def prepare_joint_source(vocal, binding, cache, evidence=None, feature_caches=(), model_cache=None,
                         decision_path=None, allow_review=False):
    from first_generation_source import prepare_first_source, replay_first_voice, UnresolvedFirstSource
    if decision_path is not None and read_json(decision_path).get('version') != 5:
        # Explicit legacy decisions retain their original policy and music.
        return prepare_first_source(vocal, binding, cache, evidence, feature_caches, model_cache, decision_path)
    if decision_path is not None:
        if evidence is not None or model_cache is not None:
            raise ValueError('冻结联合拍序不能同时重选原声证据。')
        from first_generation_source import load_first_decision
        from source_timing_acceptance import require_isolated_output
        bound = load_first_decision(decision_path, binding, allow_review=allow_review)
        work = require_isolated_output(Path(cache).parent / 'first_source_meter', Path(__file__).resolve().parents[1])
        work.mkdir(parents=True, exist_ok=False)
        path = work / 'joint_rhythm/decision.json'
        result = bound['result']
        save_json(path, bound)
    else:
        parent, parent_path = prepare_first_source(vocal, binding, cache, evidence, feature_caches, model_cache, prepare_only=True)
        work = Path(parent_path).parent / 'joint_rhythm'
        observations, arrays = prepare_observations(binding, parent, work / 'observations')
        result = decide_joint(parent, arrays)
        path = work / 'decision.json'
        bound = make_joint_bound(parent_path, parent, work / 'observations/observations.json', result)
        save_json(path, bound)
    from source_meter_hypotheses import require_meter_resolution
    require_meter_resolution(result)
    if result['status'] != 'passed' and not allow_review:
        raise UnresolvedFirstSource(path, result)
    first = result['effective_source_clock']['beats']
    needs_head = first[0]['seconds'] > float(np.median(np.diff([b['seconds'] for b in first[:9]])))
    if needs_head and not allow_review:
        raise ValueError('原声引子缺少可靠拍点，仅允许另存待校对草稿，不伪造已观测拍序。')
    correction = {'version': 4 if needs_head else 3, 'decision_path': str(path.resolve()), 'decision_sha256': sha256(path),
                  'source_vocal_project_sha256': binding['vocal_project_sha256'], 'lyric_onset_version': 1, 'tied_lyric_version': 1,
                  'allow_local_review': bool(allow_review), 'projection_policy': 'joint_original_clock_and_raw_syllables_with_review_head_v2' if needs_head else 'joint_original_clock_and_raw_syllables_v1'}
    from listening_reviews import for_recording
    listening = for_recording(binding)
    sections = listening.get('sections')
    if sections:
        correction['listening_sections'] = sections
    if listening.get('lyrics'):
        correction['listening_lyrics'] = listening['lyrics']
    updated = replay_first_voice(read_json(binding['vocal_project']), binding, correction)
    save_json(Path(cache).parent / 'first_source_meter/accepted_vocal_project.json', updated)
    return updated, {'status': 'joint_original_clock_retained', 'decision_path': str(path.resolve()),
                     'decision_sha256': sha256(path), 'review_required': updated['timing']['source_rhythm_review']['status'] != 'passed',
                     'issues': deepcopy(updated['timing']['source_rhythm_review']['issues']), 'scope': 'source_bound_rhythm_not_whole_music_acceptance'}

