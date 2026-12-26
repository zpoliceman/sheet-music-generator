"""Acoustic evidence for a connection between two measured guitar pitches."""
from accompaniment_observations_v311 import HIGH_MIDI, LOW_MIDI
from accompaniment_observations_v38 import US
from accompaniment_phrase_recovery import blocked_onset, recovered_event
from accompaniment_plan_v39 import _inside
from guitar_phrase_correspondence import contour_slot, contour_support

KINDS = ('hammer_on', 'pull_off', 'slide', 'pluck')


def _energy_switch(probe):
    drop = probe['predecessor_drop_db']
    return drop >= 2.0 or probe['target_rise_db'] >= 3 and drop >= 1.


def weak_pitch_peak(matrix, bar, target):
    """Require the candidate band to lead both adjacent semitones at its attack."""
    if matrix is None:
        return None
    tick, pitch = target['slot_tick'], target['pitch']
    if not LOW_MIDI <= pitch <= HIGH_MIDI or not contour_support(matrix, bar, tick, pitch):
        return False
    column = matrix[:, contour_slot(bar, tick)]
    i = pitch - LOW_MIDI
    return all(column[i] >= column[j] for j in (i-1, i+1) if 0 <= j < len(column))


def _polyphonic_transfer(probe, target, spectral_peak):
    # Older packets may have no contour. Require stronger independent
    # observations before using the relaxed probe contrast in that case.
    supported = spectral_peak is True or (spectral_peak is None and len(set(target['views'])) >= 3
                                          and target['contrast_db'] >= 2.2)
    return (len(set(target['views'])) >= 2 and target['band_db'] >= -56. and target['contrast_db'] >= 0.
            and supported
            and probe['predecessor_drop_db'] >= 10. and probe['target_rise_db'] >= 8.
            and probe['target_band_db'] >= -50. and probe['pluck_transient_ratio'] <= .15
            and abs(probe['gap_us']) <= 45_000)


def classify_probe(probe, *, confirmed_target=False, weak_target=None, spectral_peak=None):
    """Return (kind, confidence) for the measured transition, or None."""
    delta, ioi = probe['delta_pitch'], probe['ioi_us']
    ratio, drop, glide = (probe[k] for k in ('pluck_transient_ratio', 'predecessor_drop_db', 'glide_score'))
    contrast_floor = 2.2
    if confirmed_target and probe['target_rise_db'] >= 6. and drop >= 6.:
        contrast_floor = -2.
    elif weak_target is not None:
        if _polyphonic_transfer(probe, weak_target, spectral_peak):
            contrast_floor = -1.5
        elif (len(set(weak_target['views'])) < 2 or weak_target['contrast_db'] < 2.2
              or weak_target['band_db'] <= -86):
            return None
    if (not 1 <= abs(delta) <= 4 or not 30_000 <= ioi <= 320_000
            or probe['target_band_db'] <= -86 or probe['target_contrast_db'] < contrast_floor):
        return None
    if glide >= .48:
        return 'slide', round(min(.99, .55 + .43 * glide), 3)
    if ratio >= .95:
        return 'pluck', round(min(.99, .62 + .2 * ratio), 3)
    switch = _energy_switch(probe)
    soft = ratio <= .65 or (switch and (probe['target_rise_db'] <= 2 or ioi <= 220_000))
    if abs(delta) <= 3 and abs(probe['gap_us']) <= 90_000 and switch and soft:
        return ('hammer_on' if delta > 0 else 'pull_off',
                round(min(.97, .60 + .04 * min(6., drop) + .12 * max(0., 1 - ratio)), 3))
    return None


def _edge(a, b, kind, confidence, evidence):
    return dict(id=f"legato_{a['id']}_{b['id']}", from_ref=a['id'], to_ref=b['id'], kind=kind,
                confidence=confidence, evidence=evidence, from_pitch=a['pitch'], to_pitch=b['pitch'],
                measure=b['measure'])


def connection_kind(probe, left, right, *, confirmed, legacy=False, spectral_peak=None):
    """Admission shared by the planner and the offline probe verifier."""
    if not 30_000 <= right['start_us'] - left['start_us'] <= 320_000 or right['slot_tick'] <= left['slot_tick']:
        return None
    result = classify_probe(probe, confirmed_target=not legacy and confirmed,
                            weak_target=right if not legacy and not confirmed else None,
                            spectral_peak=spectral_peak)
    if result is None or confirmed:
        return result
    if (result[0] == 'pluck' or not _energy_switch(probe) or not 30_000 <= probe['ioi_us'] <= 280_000
            or abs(probe['gap_us']) > 75_000 or abs(probe['delta_pitch']) > 3
            or legacy and (right['contrast_db'] < 2.2 or right['band_db'] <= -86)
            or abs(right['start_us'] - left['end_us']) > 75_000):
        return None
    return result


def direct_connections(independent, candidates, probes, coupled, blocked, *, legacy=False, bars=None, contours=None):
    """Measure links from frozen attacks. Weak targets cannot start another link."""
    source = {r['id']: r for r in independent}
    guitar = {r['id']: r for r in candidates if r['family'] == 'guitar'}
    guitar.update(source)
    options = []
    for p in probes:
        a, b = source.get(p['from_id']), guitar.get(p['to_id'])
        if not a or not b or coupled(b) or blocked(a, b):
            continue
        confirmed = b['id'] in source
        matrix = (contours or {}).get(b['measure'])
        peak = weak_pitch_peak(matrix, bars[b['measure']], b) if matrix is not None and not confirmed else None
        result = connection_kind(p, a, b, confirmed=confirmed, legacy=legacy, spectral_peak=peak)
        if result is None:
            continue
        kind, confidence = result
        evidence = dict(p, method='pair_probe')
        edge = _edge(a, b, kind, confidence, evidence)
        options.append((edge, abs(b['start_us'] - a['end_us'])))
    used_from, used_to = set(), set()
    for edge, _ in sorted(options, key=lambda option: (-option[0]['confidence'], option[1], option[0]['id'])):
        a, b, kind = edge['from_ref'], edge['to_ref'], edge['kind']
        if b in used_to or (kind != 'pluck' and a in used_from):
            continue
        used_to.add(b)
        if kind != 'pluck':
            used_from.add(a)
        yield edge


def attach(independent, candidates, events, links, direct, bars, contours, matches, probes,
           windows, protection, clock, quiet, terminal_us, replaced, *, legacy=False, disputes=None):
    """Attach local rescues and transfer confirmed donor links to verified copy slots."""
    by_bar = {b['number']: b for b in bars}
    frozen = {r['id']: r for r in independent}
    candidates = {r['id']: r for r in candidates if r['family'] == 'guitar'}
    observed = {ref: e for e in events for ref in e['target_observation_refs']}
    by_slot = {(e['start_tick'], e['pitch']): e for e in events}
    independent_slots = {(r['slot_tick'], r['pitch']) for r in independent}
    output = []
    for edge in direct:
        a, b = edge['from_ref'], edge['to_ref']
        if a in replaced or b in replaced:
            continue
        if b in frozen:
            output.append(edge)
            continue
        note = candidates[b]
        event = observed.get(b)
        if event is None:
            start = note['slot_tick']
            if (start in (disputes or {}).get(note['measure'], ()) or (start, note['pitch']) in by_slot
                    or (start, note['pitch']) in independent_slots):
                continue
            end = min(clock.total_ticks, start + note['length_tick'])
            event = recovered_event(by_bar[note['measure']], start, end, note['pitch'], 'weak_guitar_rescue',
                                    frozen[a], note, None, 'weak_legato')
            events.append(event)
            by_slot[start, note['pitch']] = event
        event['technique_candidate'] = edge['kind']
        output.append(dict(edge, id=f"legato_{a}_{event['id']}", to_ref=event['id']))

    recovered = {r['id']: r for r in events}
    probe_map = {(p['from_id'], p['to_id']): p for p in probes}
    target_claims = {r['to_ref'] for r in output}
    for edge in direct:
        donor_a, donor_b = edge['from_ref'], edge['to_ref']
        if edge['kind'] == 'pluck' or donor_b not in frozen or donor_a in replaced or donor_b in replaced:
            continue
        for match in matches:
            ident = match['id']
            a, b = links.get((ident, donor_a)), links.get((ident, donor_b))
            if a is None or b is None or b in target_claims or a in replaced or b in replaced:
                continue
            left, right = recovered.get(a, frozen.get(a)), recovered.get(b, frozen.get(b))
            if not any(r.get('origin') == 'phrase_copy' for r in (left, right)):
                continue
            start = left.get('slot_tick', left['start_tick'])
            stop = right.get('slot_tick', right['start_tick'])
            release = left['end_tick'] if a in recovered else start + left['length_tick']
            ioi = round((clock.seconds(stop) - clock.seconds(start)) * US)
            gap = round((clock.seconds(stop) - clock.seconds(release)) * US)
            if (not 30_000 <= ioi <= 320_000 or abs(gap) > 90_000
                    or right['pitch'] - left['pitch'] != edge['to_pitch'] - edge['from_pitch']
                    or _inside(windows, start) is not _inside(windows, stop)
                    or blocked_onset(start, stop + 1, round(clock.seconds(start) * US), windows, protection,
                                     clock, quiet, terminal_us)):
                continue
            supported = all(contour_support(contours.get(r['measure']), by_bar[r['measure']], tick, r['pitch'])
                            for r, tick in ((left, start), (right, stop)))
            if not supported:
                continue
            left_ref = left.get('target_observation_refs', [a])
            right_ref = right.get('target_observation_refs', [b])
            local = probe_map.get((*left_ref, *right_ref))
            weak = candidates.get(right_ref[0]) if right_ref and not legacy and b not in frozen else None
            peak = weak_pitch_peak(contours.get(weak['measure']), by_bar[weak['measure']], weak) if weak else None
            if (local and (measured := classify_probe(local, confirmed_target=not legacy and b in frozen,
                                                      weak_target=weak, spectral_peak=peak)) is not None
                    and measured[0] != edge['kind']):
                continue
            evidence = dict(method='phrase_copy', phrase_match_id=ident, donor_legato_id=edge['id'],
                            donor_observation_refs=[donor_a, donor_b], target_ioi_us=ioi, target_gap_us=gap)
            if not legacy:
                evidence['pluck_transient_ratio'] = edge['evidence']['pluck_transient_ratio']
            output.append(_edge(left, right, edge['kind'], round(.85 * edge['confidence'], 3), evidence))
            target_claims.add(b)
            if b in recovered:
                right['technique_candidate'] = edge['kind']
    return sorted(output, key=lambda r: r['id'])
