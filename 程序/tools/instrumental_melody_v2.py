"""Pitch-specific attacks, competing voices and band-limited releases in source seconds."""
from pathlib import Path
from tempfile import TemporaryDirectory
import math

import numpy as np
from scipy.ndimage import maximum_filter1d
from scipy.signal import find_peaks

from accompaniment_analysis import SongClock
from instrumental_entry_gate import (checked_path, digest_file, features, instrument_sections,
                                     resolve_sources, source_candidates)
from instrumental_source_melody import MODEL_REL, ROOT, fingerprint, track_evidence
from score_export import read_json


def _read_cache(path, name, policy, trusted_hashes=()):
    meta = read_json(path.with_suffix('.json'))
    if (meta.get('binding') != policy or meta.get('source_name') != name or
            meta.get('npz_sha256') != digest_file(path)):
        raise ValueError('器乐多音缓存元数据或 SHA-256 不符')
    if trusted_hashes and set(trusted_hashes) != {meta['npz_sha256']}:
        raise ValueError('器乐多音缓存与工程记录的 SHA-256 不符')
    with np.load(path, allow_pickle=False) as data:
        arrays = {k: data[k] for k in ('times', 'note', 'onset', 'spectral')}
    times = arrays['times']
    if (times.ndim != 1 or not len(times) or not np.isfinite(times).all() or
            np.any(np.diff(times) <= 0)):
        raise ValueError('器乐多音缓存时间戳必须有限且严格递增')
    for k in ('note', 'onset', 'spectral'):
        z = arrays[k]
        if (z.shape != (len(times), 88) or not np.isfinite(z).all() or np.min(z) < 0 or
                (k != 'spectral' and np.max(z) > 1.0001)):
            raise ValueError('器乐多音缓存阵列无效: ' + k)
    return arrays, {'source': name, 'binding': policy, 'npz_sha256': meta['npz_sha256']}


def _cache(shared, guitar, bindings, source_dir, cache_dir):
    name = 'other'
    src = bindings.get(name) or shared.get('input_binding', {}).get('sources', {}).get(name, {})
    if not src.get('sha256'):
        return None, {}
    model = ROOT / MODEL_REL
    if not model.is_file():
        return None, {}
    policy = dict(inference_version=1, frame_aggregation=4, source_sha256=src['sha256'],
                  offset_seconds=src.get('offset_seconds', 0.), model_sha256=digest_file(model))
    filename = 'polyphonic_' + fingerprint(policy)[:24] + '.npz'
    articulation = guitar.get('guitar_voice_plan', {}).get('articulation', {})
    trusted = set()
    dirs = []
    for check in articulation.get('attack_checks', {}).values():
        for item in (check,*check.get('observations', [])):
            if item.get('source') != name or not item.get('evidence_path'):
                continue
            evidence = checked_path(item['evidence_path'])
            if evidence.name == filename and item.get('evidence_sha256'):
                dirs.append(evidence.parent)
                trusted.add(item['evidence_sha256'])
    if source_dir:
        source = checked_path(source_dir)
        dirs.extend((source, source/'features', source.parent/'arrangement/features'))
    for record in guitar.get('source_rhythm_evidence', {}).get('sources', []):
        if record.get('cache') and record.get('source') == name:
            dirs.append(checked_path(record['cache']).parent)
    if cache_dir:
        dirs.append(checked_path(cache_dir))
    for folder in dict.fromkeys(dirs):
        for path in (folder/filename, folder/'instrumental_source'/filename, folder/(filename+'.cache')/filename):
            if path.is_file() or path.with_suffix('.json').is_file():
                return _read_cache(path, name, policy, trusted)
    if cache_dir and name in bindings:
        dest = checked_path(cache_dir)
        if '可编辑工程' in dest.parts:
            raise ValueError('多音缓存输出必须位于独立目录')
        dest.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=dest) as temp:
            bundle = Path(temp)/'complete'
            track = track_evidence(name, src, bundle)
            temp_path = Path(track['path'])
            result = _read_cache(temp_path, name, policy, trusted)
            published = dest/(filename+'.cache')
            try:
                bundle.rename(published)
            except OSError:
                if not published.is_dir():
                    raise
                return _read_cache(published/filename, name, policy, trusted)
        return result
    return None, {}


def _audio_track(c):
    # No model cache: extract the same pitch-specific envelopes from audio.
    a = c['band'][::3]
    t = c['times'][::3]
    before = a[np.maximum(np.arange(len(a))-3, 0)]
    rise = np.maximum(0., a-before) / np.maximum(1.e-8, a)
    local = a / np.maximum(1.e-8, maximum_filter1d(a, size=9, axis=1))
    note = local * np.sqrt(a / np.maximum(1.e-8, a.max(axis=1, keepdims=True)))
    return {'times': t, 'note': note, 'onset': note * rise, 'spectral': a}


def _envelope_at(times, band, x):
    j = int(np.searchsorted(times, x))
    n = len(times)
    left = max(0, np.searchsorted(times, x-.16))
    right = max(left+1, np.searchsorted(times, x-.04))
    lower = max(0,j-1)
    upper = min(n,max(lower+1,np.searchsorted(times,x+.14)))
    after = band[lower:upper].max(axis=0)
    past = np.median(band[left:right], axis=0) if left < n else after
    return after, np.clip(1.-past/np.maximum(after,1.e-8),0.,1.)


def _harmonic_penalty(times, band, x, q, onset, activation, amp):
    left, right = np.searchsorted(times, [x-.10,x+.22])
    if right-left < 3:
        return 0.
    tones = band[left:right]
    for interval in (12, 19, 24, 28, 31, 34, 36):
        parent = q-interval
        if parent < 0:
            continue
        loud_parent = amp[parent] >= amp[q]*1.65 and activation[parent] >= .25
        established_fundamental = (interval == 12 and activation[parent] >= max(.45,1.8*activation[q]) and
                                   amp[parent] >= amp[q]*.60)
        if not (loud_parent or established_fundamental):
            continue
        if onset[q] >= onset[parent]+.13:
            continue
        # A high-order partial separated by weak intervening harmonics can
        # itself be a played upper note. Check for its own rising octave
        # before attributing synchronous keys to one bass fundamental.
        if interval >= 24 and q+12 < len(amp) and amp[q+12] > amp[q]*.23:
            between = [amp[parent+d] for d in (12,19,24,28,31) if d < interval]
            own_octave = tones[:,q+12]
            baseline = own_octave[times[left:right] < x-.025]
            if (len(between) >= 2 and max(between) < amp[q]*.65 and len(baseline) and
                    np.median(baseline) < own_octave.max()*.35):
                continue
        a, b = tones[:,q], tones[:,parent]
        a = a / max(float(a.max()),1.e-8)
        b = b / max(float(b.max()),1.e-8)
        shape_error = float(np.mean(abs(a-b)))
        # A delayed attack or a differently decaying child is independent.
        if shape_error < .115:
            return 1.5
    return 0.


def _has_restrike(curve, pitch, previous, current):
    times, band = curve
    a,b = np.searchsorted(times,[previous,current+.055])
    env = band[a:b,pitch-21]
    if len(env) < 3:
        return False
    before = np.maximum.accumulate(env)
    after = np.maximum.accumulate(env[::-1])[::-1]
    return bool(np.any((before > 1.e-7) & (env < before*.82) & (env < after*.82)))


def _weak_upper(track, x, pitch, neighbors, onset, rise, end):
    # A band with its own clear transient remains eligible even when it is quiet.
    if onset >= .68 or rise >= .78:
        return False
    a,b = np.searchsorted(track['times'],[x-.06,end])
    if b <= a:
        return False
    energy = track['spectral'][a:b]
    main_peak = max(float(energy[:,p-21].max()) for p in neighbors)
    return energy[:,pitch-21].max() < main_peak*.55


def _candidates(x, seed, track, curve, context, previous=None, following=None):
    times = track['times']
    i = min(len(times)-1, np.searchsorted(times, x-.012))
    if x < times[0]-.06 or x > times[-1]+.06:
        return []
    onset = track['onset'][max(0,i-1):i+2].max(axis=0)
    active = track['note'][i:i+3].max(axis=0)
    t, band = curve
    if x < t[0]-.06 or x > t[-1]+.06:
        return []
    amp, rise = _envelope_at(t, band, x)
    if amp.max() < 1.e-5:
        return []
    region = np.empty(88)
    for l,r in ((0,31),(31,51),(51,69),(69,88)):
        region[l:r] = amp[l:r]/max(float(amp[l:r].max()),float(amp.max())*.045,1.e-7)
    candidates = []
    seed_q = seed['pitch_midi']-21 if seed else None
    possible = (active >= .18) & (onset >= .36) & (region >= .12) & (amp >= amp.max()*.023)
    trusted_pitch = None
    repeat = previous is not None and x-previous['source_start_seconds'] < .23
    neighbors = [previous['pitch_midi'],following['pitch_midi']] if previous and following else []
    can_return = bool(neighbors and abs(neighbors[0]-neighbors[1]) <= 3 and
                      x-previous['source_start_seconds'] <= 1. and following['source_start_seconds']-x <= 1.)
    if seed_q is not None and 0 <= seed_q < 88:
        p = seed['pitch_midi']
        suspect_upper = can_return and p-max(neighbors) >= 6
        suspect_repeat = seed.get('verified_repluck') or (repeat and previous['pitch_midi'] == p)
        suspect_harmonic = _harmonic_penalty(t,band,x,seed_q,onset,active,amp) > 0
        if not (suspect_upper or suspect_repeat or suspect_harmonic):
            # Only ordinary, independently sounding legato seeds benefit from
            # the historical prior. Ambiguous attacks enter as ordinary candidates.
            trusted_pitch = p
            possible[seed_q] |= active[seed_q] >= .24 and region[seed_q] >= .15
    for q in np.flatnonzero(possible):
        p = int(q)+21
        is_seed = p == trusted_pitch
        if repeat and previous['pitch_midi'] == p:
            if not _has_restrike(curve,p,previous['source_start_seconds'],x):
                continue
        if can_return and p-max(neighbors) >= 6:
            if _weak_upper(track,x,p,neighbors,onset[q],rise[q],min(x+.28,following['source_start_seconds']+.14)):
                continue
        if not is_seed and rise[q] < .42:
            continue
        if not is_seed and (onset[q] < .42 or (active[q] < .24 and onset[q] < .65)):
            continue
        # Non-peak bins around one loud note do not constitute a second part.
        if not is_seed and 0 < q < 87 and amp[q] < max(amp[q-1],amp[q+1])*.57:
            continue
        score = (onset[q]*1.1 + min(active[q],.65)*.66 + rise[q]*.52 +
                 math.sqrt(region[q])*.46 + min(.48, max(-.65,(p-context)*.036)))
        score -= _harmonic_penalty(t,band,x,q,onset,active,amp)
        if is_seed:
            score += .68
        if context-p > 11:
            score -= .65
        candidates.append({'pitch_midi': p, 'source_start_seconds': float(x),
                           'onset_strength': round(float(onset[q]),5),
                           'relative_peak': round(float(region[q]),5),
                           'voice_weight': round(float(min(1., .48*onset[q]+.32*rise[q]+.20*region[q])),5),
                           'attack_rise': round(float(rise[q]),5), 'score': float(score)})
    return sorted(candidates, key=lambda n:(-n['score'],-n['pitch_midi']))[:6]


def _event_groups(track, curve, old, start, end):
    t = track['times']
    idx = np.flatnonzero((t >= start-.000001) & (t < end))
    if not len(idx):
        return []
    seeds = [n for n in old if start-.000001 <= n['source_start_seconds'] < end]
    seeds.sort(key=lambda n:n['source_start_seconds'])
    anchors = [(n['source_start_seconds'],n) for n in seeds]
    on = track['onset'][idx]
    active = maximum_filter1d(track['note'][idx],3,axis=0)
    spec = track['spectral'][idx]
    # Seek pitch-specific attacks even while another voice is still ringing.
    # Keep local onset peaks from each register until deciding the principal voice.
    locations = []
    for q in range(88):
        peaks = find_peaks(np.r_[0,on[:,q],0], height=.40, distance=3)[0]-1
        for k in peaks:
            if (active[max(0,k-1):k+3,q].max() >= .20 and
                    spec[max(0,k-1):k+3,q].max() >= spec[max(0,k-1):k+3].max()*.025):
                locations.append((float(on[k,q]),float(t[idx[k]])))
    for strength, x in sorted(locations, key=lambda pair:(-pair[0],pair[1])):
        if any(abs(x-y) < .115 for y,_ in anchors):
            continue
        anchors.append((x,None))
    groups = []
    history = sorted(old,key=lambda n:n['source_start_seconds'])
    history_times = np.array([n['source_start_seconds'] for n in history])
    for x,seed in sorted(anchors, key=lambda pair:pair[0]):
        nearby = [n['pitch_midi'] for n in old if abs(n['source_start_seconds']-x)<2.5]
        context = float(np.median(nearby)) if nearby else 66.
        before = int(np.searchsorted(history_times,x-.005))
        after = int(np.searchsorted(history_times,x+.005))
        previous = history[before-1] if before else None
        following = history[after] if after<len(history) else None
        candidates = _candidates(x,seed,track,curve,context,previous,following)
        # With an established source voice, adding a new attack requires a
        # confident independent upper attack or an articulated mid-register line.
        if old and (not seed or not any(n['pitch_midi']==seed['pitch_midi'] for n in candidates)):
            candidates = [n for n in candidates if
                          (n['pitch_midi'] >= context-4 and n['score'] >= 1.76 and
                           n['attack_rise'] >= .58) or
                          (n['pitch_midi'] >= context-10 and n['onset_strength'] >= .76 and
                           n['attack_rise'] >= .74 and n['relative_peak'] >= .67)]
        if candidates:
            groups.append(candidates)
    return groups


def _select(groups):
    paths, parents = [], []
    for idx, group in enumerate(groups):
        row, links = [], []
        for n in group:
            if not idx:
                row.append(n['score'])
                links.append(-1)
                continue
            earlier = groups[idx-1]
            def continuity(j):
                distance = abs(earlier[j]['pitch_midi']-n['pitch_midi'])
                cost = min(.79, .043*distance)
                if distance >= 9:
                    cost += .16
                elapsed = n['source_start_seconds'] - earlier[j]['source_start_seconds']
                # Permit a fresh voice to enter after a spaced attack. A distant
                # high note must not drag a strongly supported earlier attack up.
                if distance >= 18:
                    cost *= min(1.,.45 / max(.01,elapsed))
                return paths[-1][j] - cost
            j = max(range(len(earlier)), key=continuity)
            row.append(continuity(j)+n['score'])
            links.append(j)
        paths.append(row)
        parents.append(links)
    if not groups:
        return []
    j = int(np.argmax(paths[-1]))
    selected = []
    for i in reversed(range(len(groups))):
        selected.append(groups[i][j])
        j = parents[i][j]
    return selected[::-1]


def _principal_attacks(rows, track):
    """Drop a weak, short upper excursion when both adjoining attacks carry the main line."""
    if len(rows) < 3:
        return rows
    kept = [rows[0]]
    for previous, note, following in zip(rows, rows[1:], rows[2:]):
        x = note['source_start_seconds']
        high = note['pitch_midi']
        neighbors = [r['pitch_midi'] for r in (previous, following)]
        brief_excursion = (x-previous['source_start_seconds'] <= 1.0 and
                           following['source_start_seconds']-x <= .32 and
                           max(neighbors) <= high-6 and abs(neighbors[0]-neighbors[1]) <= 3)
        if brief_excursion and _weak_upper(track,x,high,neighbors,note['onset_strength'],
                                           note['attack_rise'],following['source_start_seconds']+.14):
            continue
        kept.append(note)
    return [*kept,rows[-1]]


def _single_attack(rows,curve):
    """Two close attacks of the same note require a release valley followed by new growth."""
    kept = []
    for row in rows:
        x = row['source_start_seconds']
        if (kept and row['pitch_midi'] == kept[-1]['pitch_midi'] and
                x-kept[-1]['source_start_seconds'] < .23 and
                not _has_restrike(curve,row['pitch_midi'],kept[-1]['source_start_seconds'],x)):
            continue
        kept.append(row)
    return kept


def _release(curve, row, limit):
    t, band = curve
    x = row['source_start_seconds']
    left,right = np.searchsorted(t,[x,limit])
    env = band[left:right, row['pitch_midi']-21]
    if len(env) < 3:
        return limit
    early = max(1,np.searchsorted(t[left:right], x+.18))
    crest = max(float(env[:early].max()),1.e-8)
    # Follow this fundamental's first sustained valley. A later competing
    # bass note cannot inflate this note's release time.
    width = max(1,round(.07/max(.001,float(np.median(np.diff(t))))))
    smooth = maximum_filter1d(env,size=width,mode='nearest')
    valleys = np.flatnonzero((smooth < crest*.23) & (t[left:right] >= x+.09))
    if len(valleys):
        return min(limit,float(t[left+valleys[0]]))
    return min(limit,float(t[min(len(t)-1,right-1)]) + float(np.median(np.diff(t))))


def _polyphonic_melody(bindings, clock, sections, gate, cache_dir, expected_cache_sha256, **options):
    from voice_decomposition_v3 import analyze_sections

    ir = analyze_sections(bindings, sections, gate, clock,
                          cache_dir=None if cache_dir is False else cache_dir,
                          allow_basic_pitch=cache_dir is not False,
                          expected_cache_sha256=expected_cache_sha256, **options)
    if ir is None:
        return None
    by_id = {section['section_id']: section for section in sections}
    ir['sections'] = [dict(section, section_status=ir['section_status'][section['section_id']])
                      for section in sections]
    backend = ir['source_backend']
    output = {'version': 3, 'notes': [], 'polyphonic_ir': ir,
              'verified_lead_attacks': ir['verified_lead_attacks'],
              'bindings': {'audio': bindings, 'cache': {
                  'cache_key': ir.get('cache_key'), 'cache_sha256': ir.get('cache_sha256'),
                  'source_backend': backend}}}
    for event in ir['lead_voice']:
        section = by_id[event['section_id']]
        start, end = event['start_seconds'], min(event['end_seconds'], section['end_seconds'])
        if end <= start:
            continue
        start_tick = round(clock.tick(start))
        end_tick = max(start_tick + 1, round(clock.tick(end)))
        rise, energy = event['rise_dom'], event['rel_e']
        mode = event.get('stream_mode') or ir['stream_meta'][event['section_id']]['mode']
        output['notes'].append(dict(id='source_inst_' + event['event_id'],
            polyphonic_event_id=event['event_id'], stream_mode=mode, source_backend=backend,
            verified_attack=event['verified_attack'],
            section=section['kind'], section_id=event['section_id'], pitch_midi=event['pitch_midi'],
            source_start_seconds=start, source_end_seconds=end, start_tick=start_tick,
            end_tick=end_tick, duration_ticks=end_tick-start_tick, onset_strength=rise,
            attack_rise=rise, relative_peak=energy,
            voice_weight=round(.45 * rise + .35 * min(1., energy) +
                               .20 * min(1., len(event['views']) / 3), 5)))
        if event.get('rescue_verified'):
            output['notes'][-1].update(rescue_verified=True, rescue_reason=event['rescue_reason'])
        if ir.get('voice_policy_version') == '3.3' and event.get('motif_id'):
            output['notes'][-1].update({k: event[k] for k in
                ('motif_id', 'phrase_id', 'motif_role', 'register_tier', 'recovered_by')})
    output['digest'] = fingerprint(output)
    return output


def extract_melody(shared, vocal, guitar, gate, sources=None, *, source_dir=None, cache_dir=None,
                   expected_cache_sha256=None, voice_policy_version="3.2", ymt3_policy="auto",
                   strum_context=None, allow_empty=False):
    import os
    if ymt3_policy not in ("required", "auto", "off"):
        raise ValueError("未知转录策略")
    enabled = ymt3_policy != "off"
    if enabled:
        expected_cache_sha256 = os.environ.get("SMG_YOURMT3_EXPECTED") or expected_cache_sha256
    bindings = resolve_sources(shared,sources,source_dir) if sources is not None else gate['source_bindings']
    clock = SongClock(vocal) if 'timing' in vocal else None
    sections = list(instrument_sections(shared, clock)) if clock is not None else []
    if sections or allow_empty:
        if enabled and not {'other', 'accompaniment'} <= bindings.keys():
            from polyphonic_ir_v3 import load_ymt3_cache

            original = shared.get('input_binding', {}).get('sources', {})
            # A missing waveform can prevent acoustic verification. Still
            # validate the expected cache if its filename is known and present.
            load_ymt3_cache({**original, **bindings}, None if cache_dir is False else cache_dir,
                            expected_sha256=expected_cache_sha256)
        polyphonic = _polyphonic_melody(bindings, clock, sections, gate, cache_dir, expected_cache_sha256,
                                        voice_policy_version=voice_policy_version, use_ymt3=enabled,
                                        strum_context=strum_context)
        if ymt3_policy == "required" and (not polyphonic or
                polyphonic["polyphonic_ir"]["source_backend"] != "polyphonic_v3_ymt3"):
            raise ValueError("未使用指定的 YourMT3+ 转录")
        if polyphonic is not None:
            return polyphonic
    track, cache = _cache(shared,guitar,bindings,source_dir,cache_dir)
    output = {'version': 2,'notes': [],'bindings': {}}
    if not bindings and track is None:
        output['digest'] = fingerprint(output)
        return output
    output['bindings'] = {'audio': bindings, 'cache': cache}
    for sec in sections:
        a,b = sec['start_seconds'],sec['end_seconds']
        local = next((c for name in ('other','accompaniment','mix','bass') if name in bindings
                      and (c := features(bindings[name],a,b)) is not None),None)
        current = track if track is not None else (_audio_track(local) if local is not None else None)
        if current is None:
            continue
        curve = (local['times'],local['band']) if local is not None else (current['times'],current['spectral'])
        old = [n for n in source_candidates(shared,guitar) if n.get('source_start_seconds') is not None
               and a <= n['source_start_seconds'] < b]
        groups = []
        for zone in gate['allowed_onset_intervals']:
            if zone['section_id'] == sec['section_id']:
                for group in _event_groups(current,curve,old,zone['start_seconds'],zone['end_seconds']):
                    # The physical planning layer owns the actual measure-relative
                    # grid. Keep even a narrow pickup window between legacy grid points.
                    x = group[0]['source_start_seconds']
                    source_tick = round(clock.tick(x))
                    if zone['start_tick'] == 0 and source_tick < 0:
                        # Some master recordings contain multiple played notes
                        # before the first printed beat. Keep their ordering and
                        # releases in source coordinates until the notation pass.
                        tick = source_tick
                    else:
                        tick = min(zone['end_tick']-1,max(zone['start_tick'],source_tick))
                    groups.append([{**n,'start_tick':tick} for n in group])
        rows = _single_attack(_principal_attacks(_select(groups),current),curve)
        for i,n in enumerate(rows):
            next_n = rows[i+1] if i+1<len(rows) else None
            limit = next_n['source_start_seconds'] if next_n else b
            end_tick = next_n['start_tick'] if next_n else sec['end_tick']
            for rest in gate['rest_intervals']:
                if rest['section_id']==sec['section_id'] and rest['start_seconds'] > n['source_start_seconds']:
                    limit = min(limit,rest['start_seconds'])
                    end_tick = min(end_tick,rest['start_tick'])
            release = _release(curve,n,limit)
            end_tick = min(end_tick,max(n['start_tick']+1,round(clock.tick(release))))
            if end_tick <= n['start_tick']:
                continue
            row = {k:v for k,v in n.items() if k != 'score'}
            # A later, different pitch may land in the same printed sixteenth.
            # Keep an independent measurement of the first pitch so the guitar
            # can retain its actual release if it omits that competing voice.
            if (next_n and n['pitch_midi'] != next_n['pitch_midi'] and
                    0 < next_n['start_tick']-n['start_tick'] < 120):
                probe = rows[i+2]['source_start_seconds'] if i+2<len(rows) else b
                probe = min((r['start_seconds'] for r in gate['rest_intervals']
                             if r['section_id']==sec['section_id'] and n['source_start_seconds']<r['start_seconds']<probe),
                            default=probe)
                row['source_band_end_seconds'] = round(_release(curve,n,probe),6)
            row.update(id=f"source_inst_v2_{len(output['notes'])+1:05}",section=sec['kind'],
                       section_id=sec['section_id'],source_start_seconds=round(n['source_start_seconds'],6),
                       source_end_seconds=round(release,6),end_tick=end_tick,
                       duration_ticks=end_tick-n['start_tick'])
            output['notes'].append(row)
    output['digest'] = fingerprint(output)
    return output
