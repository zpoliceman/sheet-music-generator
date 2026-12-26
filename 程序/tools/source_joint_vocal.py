"""Rebuild unquantized syllable ownership and notation only on the retained joint source clock."""
from copy import deepcopy
from collections import defaultdict
import hashlib
import math
import numpy as np
from scipy.signal import correlate, find_peaks, resample_poly
from score_export import read_json, sha256, TempoMap, PPQ
from source_meter_selection import fingerprint

POLICY = {'version': 1, 'minimum_observed_voiced_seconds': .075,
          'maximum_short_core_pitch_span': 1.3, 'minimum_core_voiced_fraction': .8,
          'minimum_yin_agreement': .80, 'maximum_pitch_difference_semitones': .65,
          'minimum_vocal_dbfs': -50., 'minimum_foreground_ratio_db': -9.,
          'minimum_owner_nucleus_fraction': .50, 'maximum_old_owner_nucleus_fraction': .10,
          'original_source_files_unchanged': True, 'song_specific_rules': False}


def nuclei(char):
    return [(p['start_seconds'], p['end_seconds']) for p in char.get('phonemes', [])
            if p.get('role') == 'nucleus' and not p.get('skipped') and p.get('end_seconds', 0) > p.get('start_seconds', 0)]


def nucleus_overlap(note, char):
    return sum(max(0., min(note['end_seconds'], b) - max(note['start_seconds'], a)) for a, b in nuclei(char))


def waveform_yin(signal, sr, source_begin, a, b, pitch):
    """Framewise cumulative-difference pitch estimate, independent of the primary f0 model."""
    frequency = 440 * 2 ** ((pitch - 69) / 12)
    low = max(2, math.floor(sr / min(1800., frequency * 2.2)))
    high = min(1023, math.ceil(sr / max(45., frequency / 2.2)))
    values = []
    centers = source_begin + np.arange(len(signal) // 64 + 1) * .004
    for center in centers[(centers >= a + .025) & (centers < b - .025)]:
        idx = round((center - source_begin) * sr)
        left, right = idx - 1024, idx + 1024
        frame = np.pad(signal[max(0, left):min(len(signal), right)], (max(0, -left), max(0, right - len(signal))))
        if len(frame) != 2048:
            continue
        windows = np.lib.stride_tricks.sliding_window_view(frame[1:], 1024)[:high + 1]
        difference = np.sum((windows - windows[0]) ** 2, axis=1)
        normalized = np.ones(high + 1)
        normalized[1:] = difference[1:] * np.arange(1, high + 1) / np.maximum(1e-12, np.cumsum(difference[1:]))
        minima = np.flatnonzero((normalized[1:-1] <= normalized[:-2]) & (normalized[1:-1] < normalized[2:])) + 1
        minima = minima[(minima >= low) & (minima <= high)]
        strong = minima[normalized[minima] < .10]
        lag = int(strong[0] if len(strong) else min(minima, key=lambda i: normalized[i]) if len(minima) else low + np.argmin(normalized[low:high + 1]))
        delta = 0.
        if 0 < lag < high:
            denominator = normalized[lag - 1] - 2 * normalized[lag] + normalized[lag + 1]
            if abs(denominator) > 1e-12:
                value = .5 * (normalized[lag - 1] - normalized[lag + 1]) / denominator
                delta = float(value) if abs(value) < 1 else 0.
        values.append(float(69 + 12 * np.log2(sr / (lag + delta) / 440)))
    return values


def waveform_check(verifier, core):
    """An independent normalized waveform-periodicity check; no note/beat answer is used."""
    a, b, pitch = core['start_seconds'], core['end_seconds'], core['pitch_midi']
    wave, sr = verifier.waveform('vocals', a, b)
    backing, ar = verifier.waveform('accompaniment', a, b)
    common = math.gcd(sr, 16000)
    signal = resample_poly(wave, 16000 // common, sr // common).astype(float)
    signal -= signal.mean() if len(signal) else 0.
    if len(signal) < 512:
        return {'accepted': False, 'reason': 'too_few_actual_samples'}
    signal *= np.hanning(len(signal))
    corr = correlate(signal, signal, mode='full', method='fft')[len(signal) - 1:]
    corr /= max(1e-12, corr[0])
    low, high = round(16000 / 1100), min(len(corr) - 2, round(16000 / 50))
    peaks, _ = find_peaks(corr[low:high])
    if not len(peaks):
        return {'accepted': False, 'reason': 'no_periodic_waveform'}
    lags = peaks + low
    lag = int(max(lags, key=lambda t: corr[t]))
    measured = float(69 + 12 * np.log2(16000 / lag / 440))
    periodicity = float(corr[lag])
    rms = float(np.sqrt(np.mean(wave.astype(float) ** 2))) if len(wave) else 0.
    db = 20 * math.log10(max(rms, 1e-12))
    fg = verifier.harmonic_power(wave, sr, pitch)
    bg = verifier.harmonic_power(backing, ar, pitch)
    ratio = 10 * math.log10(max(fg, 1e-20) / max(bg, 1e-20))
    context, context_rate = verifier.waveform('vocals', a - .12, b + .12)
    divisor = math.gcd(context_rate, 16000)
    context = resample_poly(context, 16000 // divisor, context_rate // divisor).astype(float)
    estimates = waveform_yin(context, 16000, max(0., a - .12), a, b, pitch)
    agreement = float(np.mean(abs(np.asarray(estimates) - pitch) <= .55)) if estimates else 0.
    accepted = (agreement >= POLICY['minimum_yin_agreement']
                and db >= POLICY['minimum_vocal_dbfs'] and ratio >= POLICY['minimum_foreground_ratio_db'])
    return {'accepted': accepted, 'method': 'independent_raw_waveform_yin_and_periodicity',
            'waveform_midi': measured, 'periodicity': periodicity, 'yin_agreement': agreement,
            'yin_median_midi': float(np.median(estimates)) if estimates else None, 'vocal_dbfs': db,
            'foreground_ratio_db': ratio, 'independent_source_audio_checked': True}


def coverage_preserving_moves(notes, proposed):
    proposed = dict(proposed)
    # Apply only a whole set preserving at least one metered syllable owner for every existing word.
    while True:
        counts = defaultdict(int)
        for n in notes:
            if not n.get('grace') and n.get('lyric_index') is not None:
                counts[proposed.get(n['id'], n['lyric_index'])] += 1
        rejected = [n['id'] for n in notes if n['id'] in proposed and not counts[n['lyric_index']]]
        if not rejected:
            break
        for identity in rejected:
            proposed.pop(identity)
    return proposed


def release_notes_before_syllable(notes, chars):
    """Keep a lead-in note audible without placing the next word on it."""
    by_owner = defaultdict(list)
    for note in notes:
        if not note.get('grace') and note.get('lyric_index') is not None:
            by_owner[note['lyric_index']].append(note)
    changes = []
    for char in chars:
        onset = char.get('start_seconds')
        vowels = nuclei(char)
        group = by_owner.get(char['index'], [])
        if onset is None or not vowels or len(group) < 2:
            continue
        supported = next((note for note in group if abs(note['start_seconds'] - onset) <= .20
                          and nucleus_overlap(note, char) >= .055), None)
        if supported is None:
            continue
        for note in group:
            if note is supported:
                break
            if onset - note['start_seconds'] <= .28 or note['end_seconds'] > vowels[0][0] or nucleus_overlap(note, char):
                continue
            note.update(source_lyric_index=note.get('source_lyric_index', char['index']),
                        lyric_index=None, line_index=None, anchor=False)
            changes.append({'id': note['id'], 'before': char['index'], 'after': None,
                            'basis': 'lead_in_before_syllable_with_observed_vowel_on_following_note'})
    return changes


def prepare_source_syllables(original, binding, *, check_leading_notes=False):
    from musical_decode import AcousticEvidence
    from vocal_continuity import SourceVerifier
    path = original['inputs']['notes_path']
    if sha256(path) != original['inputs']['notes_sha256']:
        raise ValueError('人声连续音高来源变化。')
    analysis = read_json(path)
    evidence = AcousticEvidence(analysis, verify_audio=False)
    chars = original['lyrics']['characters']
    notes = deepcopy(original['quantized_notes'])
    verifier = None
    recovered, checks = [], []
    step = evidence.step
    for char in chars:
        for a, b in nuclei(char):
            at = np.flatnonzero((evidence.times >= a) & (evidence.times < b))
            if not len(at):
                continue
            valid = np.isfinite(evidence.midi[at])
            cuts = np.r_[0, np.flatnonzero((~valid[1:]) | (~valid[:-1]) |
                          (np.abs(np.diff(np.nan_to_num(evidence.midi[at], nan=-999))) > POLICY['maximum_short_core_pitch_span'])) + 1, len(at)]
            for left, right in zip(cuts, cuts[1:]):
                part = at[left:right]
                if len(part) * step < POLICY['minimum_observed_voiced_seconds'] or not np.isfinite(evidence.midi[part]).all():
                    continue
                values = evidence.midi[part]
                if float(np.ptp(values)) > POLICY['maximum_short_core_pitch_span']:
                    continue
                start, end = float(evidence.times[part[0]]), float(evidence.times[part[-1]] + step)
                if any(n['start_seconds'] < end - .01 and n['end_seconds'] > start + .01 for n in notes + recovered):
                    continue
                median = float(np.median(values))
                if verifier is None:
                    verifier = SourceVerifier(binding, analysis)
                options = []
                for pitch in sorted({math.floor(median), math.ceil(median)}):
                    core = {'start_seconds': start, 'end_seconds': end, 'pitch_midi': pitch}
                    check = waveform_check(verifier, core)
                    options.append((check['accepted'], check.get('yin_agreement', 0.), -abs(pitch - median), core, check))
                _, _, _, core, check = max(options, key=lambda row: row[:3])
                pitch = core['pitch_midi']
                row = {'character_index': char['index'], 'core': core, 'waveform': check}
                checks.append(row)
                if not check['accepted']:
                    continue
                identity = hashlib.sha256(repr((start, end, pitch)).encode()).hexdigest()[:16]
                recovered.append(dict(core, id='joint_voiced_' + identity, source_note_id='joint_voiced_' + identity,
                    lyric_index=char['index'], line_index=char.get('line_index'), role='main', anchor=True,
                    grace=False, source_pitch_midi=pitch, confidence=None, review_flags=['recovered_short_observed_nucleus'],
                    recovery_provenance=deepcopy(row)))
    notes = sorted(notes + recovered, key=lambda n: (n['start_seconds'], n['id']))
    lookup = {c['index']: c for c in chars}
    proposed = {}
    for n in notes:
        old = n.get('lyric_index')
        if old is None or n.get('grace') or old not in lookup:
            continue
        candidates = [c for c in chars if abs(c['index'] - old) <= 1 and c.get('line_index') == lookup[old].get('line_index') and nuclei(c)]
        if not candidates:
            continue
        winner = max(candidates, key=lambda c: nucleus_overlap(n, c))
        duration = n['end_seconds'] - n['start_seconds']
        if (winner['index'] != old and nucleus_overlap(n, winner) >= duration * POLICY['minimum_owner_nucleus_fraction']
                and nucleus_overlap(n, lookup[old]) <= duration * POLICY['maximum_old_owner_nucleus_fraction']):
            proposed[n['id']] = winner['index']
    proposed = coverage_preserving_moves(notes, proposed)
    owners = []
    for n in notes:
        if n['id'] in proposed:
            before = n['lyric_index']
            n.update(source_lyric_index=n.get('source_lyric_index', before), lyric_index=proposed[n['id']],
                     line_index=lookup[proposed[n['id']]].get('line_index'))
            owners.append({'id': n['id'], 'before': before, 'after': n['lyric_index'],
                           'basis': 'actual_adjacent_nucleus_overlap_with_coverage'})
    if check_leading_notes:
        owners.extend(release_notes_before_syllable(notes, chars))
    by_word = defaultdict(list)
    for n in notes:
        if n.get('lyric_index') is not None:
            by_word[n['lyric_index']].append(n)
    for group in by_word.values():
        for n in group:
            n['anchor'] = n is group[0]
    owners_in_time = [n['lyric_index'] for n in notes if n.get('lyric_index') is not None and not n.get('grace')]
    if any(b < a for a, b in zip(owners_in_time, owners_in_time[1:])):
        raise ValueError('原声相邻字归属出现逆序，停止并保留原识别，不能交换歌词蒙混通过。')
    originals = {n['id']: n for n in original['quantized_notes']}
    for note in notes:
        before = originals.get(note['id'])
        if before and any(note.get(k) != before.get(k) for k in ('pitch_midi', 'start_seconds', 'end_seconds', 'grace')):
            raise ValueError('原声字音准备改变已有音高或发声区间。')
    if not set(originals).issubset({n['id'] for n in notes}):
        raise ValueError('原声字音准备丢失已有音符。')
    result = deepcopy(original)
    result['quantized_notes'] = notes
    return result, {'policy': deepcopy(POLICY), 'owner_changes': owners, 'nucleus_recovery_checks': checks,
                    'recovered_notes': len(recovered), 'original_notes_retained': len(original['quantized_notes']),
                    'lyric_text_unchanged': True}


def project_joint_voice(original, binding, decision, correction):
    from first_generation_source import make_source_clock
    from source_timing_revision import project_voice, rebuild_events
    from source_meter_project import clear_superseded_layers
    clock = make_source_clock(decision, allow_review=correction.get('allow_local_review', False),
                              include_review_head=correction.get('version') == 4)
    if correction.get('listening_sections'):
        from listening_reviews import reviewed_clock
        clock = reviewed_clock(clock, correction['listening_sections'])
    prepared, audit = prepare_source_syllables(original, binding, check_leading_notes=correction.get('lyric_onset_version') == 1)
    if correction.get('listening_lyrics'):
        from listening_reviews import apply_reviewed_lyrics
        pending_cues = apply_reviewed_lyrics(prepared, correction['listening_lyrics'], binding)
    # Notation uses an observed syllable nucleus within the same physical note;
    # actual source intervals and performed playback remain independent and unchanged.
    originals = {n['id']: deepcopy(n) for n in prepared['quantized_notes']}
    notation = deepcopy(prepared['quantized_notes'])
    chars = {c['index']: c for c in prepared['lyrics']['characters']}
    seen = set()
    heads = []
    mapping = TempoMap(clock['knots'])
    for i, note in enumerate(notation):
        owner = note.get('lyric_index')
        if owner is None or owner in seen or note.get('grace'):
            continue
        seen.add(owner)
        char = chars.get(owner, {})
        available = [(a,b) for a,b in nuclei(char)
                     if min(note['end_seconds'],b) - max(note['start_seconds'],a) >= .025]
        if not available:
            continue
        a,b = available[0]
        period = 60 / mapping.tempo_at(mapping.seconds_to_quarters(note['start_seconds']))
        after = notation[i + 1]['start_seconds'] if i + 1 < len(notation) else note['end_seconds']
        if abs(a - note['start_seconds']) <= .30 * period and a < min(note['end_seconds'],after) - .025:
            observation = {'character_index':owner, 'source_start_seconds':note['start_seconds'],
                           'nucleus_start_seconds':a, 'nucleus_end_seconds':b,
                           'performed_source_interval_preserved':True}
            note['start_seconds'] = a
            note['notation_onset_observation'] = observation
            heads.append(observation)
    updated = project_voice(prepared, clock, notation)
    if correction.get('listening_sections'):
        from listening_reviews import align_reviewed_words
        align_reviewed_words(updated,clock['measure_timeline'],correction['listening_sections'])
        for note in updated['quantized_notes']:
            note['quantized_start_seconds']=mapping.quarters_to_seconds(note['start_tick']/PPQ)
            note['quantized_end_seconds']=mapping.quarters_to_seconds(note['end_tick']/PPQ)
    for note in updated['quantized_notes']:
        source = originals[note['id']]
        note['start_seconds'],note['end_seconds'] = source['start_seconds'],source['end_seconds']
        note['time_projection_source_seconds'] = [source['start_seconds'],source['end_seconds']]
        note['playback_start_tick'] = max(0,round(mapping.seconds_to_quarters(source['start_seconds']) * PPQ))
        note['playback_end_tick'] = max(note['playback_start_tick'] + 1,round(mapping.seconds_to_quarters(source['end_seconds']) * PPQ))
        note['start_error_seconds'] = note['quantized_start_seconds'] - source['start_seconds']
        note['end_error_seconds'] = note['quantized_end_seconds'] - source['end_seconds']
    audit['observed_notation_heads'] = heads
    errors = [abs(n['start_error_seconds']) for n in updated['quantized_notes'] if not n.get('grace')]
    updated['statistics']['quantization_error_seconds'] = {'median_abs':float(np.median(errors)),
        'p95_abs':float(np.percentile(errors,95)), 'max_abs':max(errors,default=0.)}

    timeline = clock['measure_timeline']
    oldmap = TempoMap(original['timing']['knots'])
    for i, segment in enumerate(updated['notation'].get('key_segments', [])):
        second = oldmap.quarters_to_seconds(original['timing']['score_start_quarter'] + segment.get('start_tick', 0) / PPQ)
        tick = 0 if i == 0 else min(timeline, key=lambda row: abs(row['start_seconds'] - second))['start_tick']
        segment.update(start_tick=tick, start_measure=next(row['number'] for row in timeline if row['start_tick'] <= tick < row['end_tick']))
    if correction.get('tied_lyric_version') == 1:
        updated['tied_lyric_version'] = 1
    rebuild_events(updated, timeline)
    if correction.get('listening_lyrics') and pending_cues:
        for cue in pending_cues:
            cue['start_tick'] = round(mapping.seconds_to_quarters(cue['start_seconds']) * PPQ)
        updated.setdefault('unpitched_lyric_cues', []).extend(pending_cues)
        from score_export import map_unpitched_lyrics
        map_unpitched_lyrics(updated)
    if any(r['mode']=='sustain' for r in correction.get('listening_lyrics', [])):
        from listening_reviews import map_reviewed_sustains
        map_reviewed_sustains(updated)
    if any(r['mode']=='omitted' for r in correction.get('listening_lyrics', [])):
        elided = {c['index'] for c in updated['lyrics']['characters'] if c.get('human_review',{}).get('status')=='user_confirmed_elided'}
        updated['lyric_mapping']['confirmed_elided_indices']=sorted(elided)
        updated['lyric_mapping']['unresolved_review_indices']=sorted(set(updated['lyric_mapping']['unmapped_character_indices'])-elided)
    clear_superseded_layers(updated)
    updated.pop('time_only_revision', None)
    review_issues = deepcopy(decision['issues'])
    head = clock.get('provisional_head')
    if head:
        audit['provisional_head_grid'] = deepcopy(head)
        review_issues.append(deepcopy(head))
    updated['joint_syllable_projection'] = audit
    updated['timing'].update(tempo_source='joint_original_drum_vocal_clock',
        bar_phase_method='joint_original_drum_vocal_continuity', requires_confirmation=bool(review_issues),
        source_rhythm_review={'status': 'needs_review' if review_issues else 'passed', 'issues': review_issues})
    updated['timing']['beat_level'] = {'version': 2, 'status': 'joint_source_selected' if decision['notation_level']['status'] == 'selected' else 'unresolved',
                                      'source_audio_sha256': binding['sources']['mix']['sha256']}
    updated['timing']['beat_origin_seconds'] = next(b['seconds'] for b in clock['beats'] if b['beat'] == 1)
    updated['timing']['score_start_seconds'] = clock['beats'][0]['seconds']
    updated['source_clock_grouping'] = {'version': 1, 'source': 'joint_original_drum_and_vocal_observations',
        'decision_sha256': correction['decision_sha256'], 'issues': deepcopy(decision['issues']),
        'observed_beat_count': len(decision['effective_source_clock']['beats']),
        **({'unobserved_head_projection': deepcopy(head)} if head else {})}
    if decision.get('joint_rhythm', {}).get('policy', {}).get('version') == 6:
        updated['source_clock_grouping']['joint_policy_version'] = 6
    return updated

