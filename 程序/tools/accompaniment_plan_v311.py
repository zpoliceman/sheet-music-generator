"""Protocol 8 shared plan. Phase two reads frozen attacks, never its own output."""
from bisect import bisect_left
from collections import defaultdict
from copy import deepcopy
from math import ceil, inf, isfinite, nextafter
from types import SimpleNamespace

import numpy as np

from accompaniment_analysis import SongClock
from accompaniment_observations_v311 import (LEGACY_FEATURE_VERSION, SILENT_DB, SLICES,
                                             bar_contours, validate_acoustic_v311)
from accompaniment_observations_v38 import US, project, sealed
from accompaniment_plan_v310 import (FAMILY_FIELDS, FINE_GRID, GRID, STYLE_US, _backing, _picking_phrases,
                                     _strong_strum, bar_index, grid_slot, limit_at_start_v310, onset_clusters)
from accompaniment_plan_v38 import (WEIGHTS, _cadence_heads, _rhythmic_support, _segments, _tail_attacks,
                                    _timeline, _voice_and_breaths, core, effective_sections)
import accompaniment_plan_v39 as precise
from accompaniment_phrase_recovery import (REASSIGNABLE, blocked_onset, copy_has_support, disputed_slots,
                                             masked_unit, recover, recovery_grid)
from accompaniment_policy import shared_plan_version_for
import guitar_articulation_evidence as articulation
from guitar_phrase_correspondence import (Harmony, Unit, _clarity, _compare, _local_slices, clear_attack,
                                          competing_donors, distinct_attacks, find_matches, local_options,
                                          match_has_cycle, unit_block, unit_signature, unit_spans)
from guitar_rhythm_beams import beat_ticks
from harmony_v2_guitar import _digest

VERSION = shared_plan_version_for(8)


def aligned_bar_slot(bars, starts, clock, us, grid, harmony, *, pitch=None):
    """Propose (bar index, score tick). The caller must also gate the source onset."""
    index, raw = recording_bar_position(bars, starts, clock, us)
    return _aligned_slot(bars, starts, clock, us, grid, harmony, index, raw, pitch)


def recording_bar_position(bars, starts, clock, us):
    """Use integer recording times to settle ties around the notated barline."""
    raw = clock.tick(us / US)
    if not bars:
        return None, raw
    at = bisect_left(starts, raw)
    end = bars[-1]['end_tick']
    for i in (at, at-1):
        if not 0 <= i <= len(starts):
            continue
        edge = starts[i] if i < len(starts) else end
        edge_us = round(clock.seconds(edge) * US)
        if us == edge_us:
            raw = edge
            break
        if abs(raw - edge) <= 1e-6:
            raw = min(raw, nextafter(edge, -inf)) if us < edge_us else max(raw, edge)
            break
    return bar_index(bars, starts, raw), raw


def _aligned_slot(bars, starts, clock, us, grid, harmony, index, raw, pitch):
    if index is None:
        return None, None
    if pitch is not None and index + 1 < len(bars):
        edge = starts[index + 1]
        ahead_us = round(clock.seconds(edge) * US) - us
        if (bars[index]['end_tick'] == edge and 0 < edge - raw <= 20 + 1e-7 and 0 < ahead_us <= 35_000
                and pitch % 12 in harmony(edge)):
            return index + 1, edge
    return index, grid_slot(bars[index], raw, grid)


def _restart_proof(peaks, probes, measured):
    pitched = precise._nearby(peaks)
    short = {p['to_id'] for p in probes if p['target_rise_db'] >= 4 and p['target_contrast_db'] >= 3
             and p['target_band_db'] > -86 and p['pluck_transient_ratio'] >= .95}

    def has_restart(row):
        local = measured.get((row['id'], row['family']))
        if local and local['band_db'] > -82 and local['rise_db'] >= 1.2:
            return True
        threshold = .75 if len(set(row['views'])) == 4 and row['contrast_db'] >= 4.5 else .85
        return row['id'] in short or any(p['drum_ratio'] < .65 and p['prominence'] >= 1
                                         and p.get('reexcitation', 0) >= threshold
                                         for p in pitched(row['start_us'], 18_000))
    return has_restart


def _attack_selector(restart):
    def select(rows, peaks):
        events = list(rows)
        legacy = {(r['id'], r['family'], r['start_us']): r for r in precise._attacks(events, peaks)}
        for r in events:
            accepted = legacy.get((r['id'], r['family'], r['start_us']))
            if accepted is not None and (r['family'] != 'guitar' or r['rise_db'] >= 1.5):
                yield accepted
            elif (r['family'] in precise.TARGETS and restart(r) and r['end_us'] - r['start_us'] >= 45_000
                  and r['band_db'] > -86 and r['band_db'] >= r['level_db'] - 28 and r['contrast_db'] >= 2.6):
                yield dict(r, verified=True, flux=True)
    return select


def _clean_ghosts(record, clock, peaks, quiet, terminal_us, select, restart, measured):
    originals = {r['id']: r for r in record['events']}
    families = [r for row in project(record, clock) for r in precise._family_rows([row])
                if r['family'] in precise.TARGETS and precise.within_recording(r['start_us'], quiet, terminal_us)]
    families.sort(key=lambda r: (r['start_us'], r['id'], r['family']))
    anchors = {(r['id'], r['family']) for r in select(families, peaks)}
    held = {}
    blocked = defaultdict(set)
    audit = []
    for r in families:
        key = r['family'], r['pitch']
        prior = held.get(key)
        local = measured.get((r['id'], r['family']))
        fading = local and local['decaying'] and local['rise_db'] <= .3
        likely_ghost = (r['rise_db'] < -1 if r['family'] == 'guitar'
                        else r['rise_db'] < -4 and fading and (local['band_db'] <= -82 or len(set(r['views'])) < 4))
        if prior and r['start_us'] <= prior['end_us'] + precise.ATTACK_US and likely_ghost and not restart(r):
            blocked[r['id']].add(r['family'])
            audit.append(dict(id=r['id'], held_ref=prior['id'], pitch=r['pitch'], family=r['family'],
                              start_us=r['start_us'], held_end_us=prior['end_us'], rise_db=r['rise_db'],
                              reason='sustained_same_pitch'))
        elif (r['id'], r['family']) in anchors:
            if prior is None or r['end_us'] >= prior['end_us']:
                held[key] = r

    clean, overrides, removed = [], {}, []
    for row in originals.values():
        forbidden = blocked.get(row['id'])
        if not forbidden:
            clean.append(row)
            continue
        candidates = [c for c in row['candidates'] if c[3] not in forbidden]
        choices = list(precise._family_rows([dict(row, candidates=candidates)])) if candidates else []
        if choices:
            chosen = max(choices, key=lambda r: (len(r['views']), r['family'] == row['family'], r['family']))
            overrides[row['id']] = dict(id=row['id'], **{k: chosen[k] for k in FAMILY_FIELDS})
            clean.append(dict(chosen, candidates=candidates))
        else:
            removed.append(row['id'])
    return dict(record, events=clean), overrides, removed, audit


def _pass1(record, clock, peaks, bars, terminal_us, probes, restarts):
    quiet = record.get('quiet_us', ())
    measured = {(r['id'], r['family']): r for r in restarts}
    restart = _restart_proof(peaks, probes, measured)
    select = _attack_selector(restart)
    clean, updates, removed, ghosts = _clean_ghosts(record, clock, peaks, quiet, terminal_us, select, restart, measured)
    resolved, superseded = precise.resolve(clean, clock, peaks, bars, terminal_us,
                                           use_repeats=False, select_attacks=select, own_family_refs=True)
    updates.update((r['id'], r) for r in resolved)
    superseded = sorted(set(superseded) | set(removed))
    resolved = [r for ident, r in sorted(updates.items()) if ident not in superseded]
    partial = dict(version=VERSION, resolved_events=resolved, superseded_events=superseded)
    rows = [r for r in precise.event_rows(dict(observations=record, plan=partial), clock)
            if precise.within_recording(r['start_us'], quiet, terminal_us)]
    attacks = list(select((r for r in rows if 'alternate_of' not in r), peaks))
    ids = {r['id'] for r in attacks if r['family'] == 'guitar'}
    guitar = [r for r in attacks if r['id'] in ids]
    alternatives = [r for row in rows if row['id'] not in ids and (row['family'] != 'guitar' or 'alternate_of' in row)
                    if (r := precise.original_candidate(row, 'guitar', clock)) is not None
                    and precise.within_recording(r['start_us'], quiet, terminal_us)]
    guitar.extend(select(alternatives, peaks))
    return clean, rows, attacks, guitar, resolved, superseded, ghosts


def _protection(shared, quiet, clock, terminal):
    fields = dict(rest_intervals='ambient_rest', ringout_intervals='ringout',
                  guitar_exit_intervals='guitar_exit', protected_intervals='protected',
                  confirmed_strum_intervals='confirmed_strum')
    spans = []
    for key, reason in fields.items():
        for r in [*shared.get(key, ()), *shared.get('source_gate', {}).get(key, ())]:
            a, z = (r['start_tick'], r['end_tick']) if isinstance(r, dict) else r
            spans.append(dict(start_tick=a, end_tick=z, reason=reason))
    for r in (*shared.get('sections', ()), *shared.get('measure_textures', ())):
        labels = {r.get(k) for k in ('state', 'kind', 'section_status')}
        if labels & {'ambient_rest', 'silence', 'analyzed_empty', 'ringout', 'guitar_exit'}:
            reason = next(k for k in ('guitar_exit', 'ringout', 'ambient_rest') if k in labels or k == 'ambient_rest')
        elif r.get('confirmed_strum') or 'confirmed_strum' in labels:
            reason = 'confirmed_strum'
        elif r.get('confirmed') and labels & {'block', 'strum', 'other_texture'}:
            reason = 'confirmed_strum' if 'strum' in labels else 'different_texture'
        else:
            continue
        spans.append(dict(start_tick=r['start_tick'], end_tick=r['end_tick'], reason=reason))
    spans.extend(dict(start_tick=ceil(clock.tick(a / US) - 1e-6), end_tick=ceil(clock.tick(z / US) - 1e-6),
                      reason='quiet') for a, z in quiet)
    if terminal < clock.total_ticks:
        spans.append(dict(start_tick=terminal, end_tick=clock.total_ticks, reason='ringout'))
    return sorted((dict(r, start_tick=max(0, r['start_tick']), end_tick=min(clock.total_ticks, r['end_tick']))
                   for r in spans if max(0, r['start_tick']) < min(clock.total_ticks, r['end_tick'])),
                  key=lambda r: (r['start_tick'], r['end_tick'], r['reason']))


def _close_windows(windows, protection):
    closes = [r for r in protection if r['reason'] in ('ambient_rest', 'ringout', 'quiet')]
    if not closes:
        return windows
    cuts = sorted({r[k] for r in (*windows, *closes) for k in ('start_tick', 'end_tick')})
    output = []
    for a, z in zip(cuts, cuts[1:]):
        closed = [r['reason'] for r in closes if r['start_tick'] <= a < r['end_tick']]
        state = ('ambient_rest' if any(r != 'ringout' for r in closed) else 'ringout' if closed
                 else precise._inside(windows, a)['state'])
        if output and output[-1]['state'] == state:
            output[-1]['end_tick'] = z
        else:
            output.append(dict(start_tick=a, end_tick=z, state=state))
    return output


def _spectral_attacks(bars, contours, metrics, protection):
    """Identify new narrow-band peaks across several slices for Pass 1 activity."""
    for bar in bars:
        measure = bar['number']
        matrix = contours.get(measure)
        detail = metrics.get(measure, {})
        if matrix is None or detail.get('other_rms_db') is None or detail['other_rms_db'] <= SILENT_DB:
            continue
        a, z = bar['start_tick'], bar['end_tick']
        data = matrix.astype(np.int16)
        previous = np.concatenate((np.full((data.shape[0], 1), -96), data[:, :-1]), axis=1)
        rising = (data >= -56) & (data >= data.max(axis=0) - 12) & (data - previous >= 8)
        for lo, hi in ((0, 8), (8, 16)):
            band, slices = np.nonzero(rising[:, lo:hi])
            if len(set(band)) < 2 or len(set(slices)) < 2:
                continue
            for i in sorted(set(slices + lo)):
                start, end = (round(a + (z - a) * t / SLICES) for t in (i, i + 1))
                if not any(r['start_tick'] <= start < r['end_tick'] for r in protection):
                    yield dict(start_tick=start, end_tick=end)


def _locate(row, bars, starts, routes, clock, harmony, windows, protection, quiet, terminal_us):
    i, raw = recording_bar_position(bars, starts, clock, row['start_us'])
    if i is None:
        return None
    if routes:
        grid = routes[i]['picking_grid']
    else:
        grid = FINE_GRID
    j, slot = _aligned_slot(bars, starts, clock, row['start_us'], grid, harmony.pitches, i, raw, row['pitch'])
    if j != i and blocked_onset(slot, slot + 1, row['start_us'], windows, protection, clock, quiet, terminal_us):
        j, slot = i, grid_slot(bars[i], raw, grid)
    length = min(clock.total_ticks - slot, max(1, round(clock.tick(row['end_us'] / US) - raw)))
    return dict(row, measure=bars[j]['number'], slot_tick=slot, length_tick=length)


def build(vocal, shared, record, full, *, recover_harmonic=True):
    clock = SongClock(vocal)
    bars = vocal['timing']['measure_timeline']
    starts = [b['start_tick'] for b in bars]
    peaks = full['peaks']
    quiet = record.get('quiet_us', ())
    decay = shared.get('terminal_decay_constraint', {}).get('observation') or {}
    terminal_seconds = decay['start_seconds'] if decay.get('status') == 'supported' else clock.seconds(clock.total_ticks)
    terminal = min(clock.total_ticks, max(0, ceil(clock.tick(terminal_seconds) - 1e-6)))
    terminal_us = round(terminal_seconds * US)
    feature = record.get('acoustic_v311') or {}
    legacy = feature.get('version') == LEGACY_FEATURE_VERSION
    probes = feature.get('pair_probes', ())
    restarts = feature.get('same_pitch_restarts', ())
    contours = bar_contours(feature)
    metrics = {r['measure']: r for r in feature.get('bar_metrics', ())}
    harmony = Harmony(shared, legacy=legacy)
    protection = _protection(shared, quiet, clock, terminal)

    clean, rows, attacks, guitar, resolved, superseded, ghosts = _pass1(record, clock, peaks, bars, terminal_us, probes, restarts)
    attack_ids = {r['id'] for r in attacks}
    primary = attacks + [r for r in guitar if r['id'] not in attack_ids]
    tail = list(_tail_attacks(shared, clock, attacks))
    rhythm = list(_rhythmic_support(shared, clock, attacks, peaks))
    cadence = list(_cadence_heads(shared, clock, attacks, peaks))
    spectral = list(_spectral_attacks(bars, contours, metrics, protection))
    timeline_attacks = [r for r in primary + tail + rhythm + cadence
                        if precise.within_recording(r['start_us'], quiet, terminal_us)]
    windows = limit_at_start_v310(_timeline(clock, timeline_attacks + spectral, peaks, quiet, precise=True,
                                           grid=FINE_GRID), primary, clock)
    activity = precise.harmonic_activity(windows, shared, clock, primary, peaks, quiet, terminal) if recover_harmonic else []
    windows = _close_windows(precise.apply_harmonic_activity(windows, activity), protection)

    def locate(row, routes=None):
        return _locate(row, bars, starts, routes, clock, harmony, windows, protection, quiet, terminal_us)

    guitar = sorted((r for r in guitar if (w := precise._inside(windows, max(0, recording_bar_position(
                     bars, starts, clock, r['start_us'])[1])))
                     and w['state'] == 'active'), key=lambda r: (r['start_us'], r['pitch'], r['id']))
    bar_indexes = {b['number']: i for i, b in enumerate(bars)}
    local = [[] for _ in bars]
    for row in guitar:
        if (r := locate(row)) is not None:
            local[bar_indexes[r['measure']]].append(r)
    voice, breaths = _voice_and_breaths(vocal, clock)
    structure = shared.get('sections', [])
    effective = effective_sections(structure, voice, clock, windows, precise=True)
    timed_attacks = sorted((r['slot_tick'], r['id'], r) for n in attacks if (r := locate(n)) is not None)
    times = [t for t, _, _ in timed_attacks]

    def segment(bar, a, z):
        group = [r for _, _, r in timed_attacks[bisect_left(times, a):bisect_left(times, z)]]
        vocal_kinds = sorted({n['kind'] for n in voice if n['start_tick'] < z and a < n['end_tick']})
        sizes = [len({r['pitch'] for r in c}) for c in onset_clusters(
            (r for r in group if r['family'] == 'guitar'), STYLE_US)]
        style = 'strum' if sizes and sum(n >= 2 for n in sizes) / len(sizes) >= .55 else 'picking' if sizes else 'other'
        result = dict(start_tick=a, end_tick=z, vocal=vocal_kinds, style=style, **core(group, precise=True))
        if bar is not None:
            piano = {r['id'] for r in group if r['family'] == 'piano'}
            picking = [r for r in local[bar_indexes[bar['number']]] if a <= r['slot_tick'] < z
                       and r.get('alternate_of') not in piano]
            result['guitar_backing'] = _backing(bar, a, z, windows, group, picking, clock)
        return result

    routes, halves, phrases = _segments(bars, segment)
    for bar, route, notes in zip(bars, routes, local):
        route['confirmed_strum'] = _strong_strum(notes, harmony.pitches, clock) or any(
            r['reason'] == 'confirmed_strum' and r['start_tick'] < bar['end_tick'] and bar['start_tick'] < r['end_tick']
            for r in protection)
        if route['confirmed_strum']:
            protection.append(dict(start_tick=bar['start_tick'], end_tick=bar['end_tick'], reason='confirmed_strum'))
    picking_local = [notes if not route['confirmed_strum'] else [] for route, notes in zip(routes, local)]
    picking = _picking_phrases(bars, routes, picking_local, windows, shared, clock, shared.get('capo_edges', ()))
    spans = {(r['start_tick'], r['end_tick'], r['reason']) for r in protection}
    protection = [dict(start_tick=a, end_tick=z, reason=reason) for a, z, reason in sorted(spans)]

    local = [[] for _ in bars]
    rows_by_bar = [[] for _ in bars]
    independent = [r for row in guitar if (r := locate(row, routes)) is not None]
    for r in independent:
        local[bar_indexes[r['measure']]].append(r)
    for row in rows:
        if (r := locate(row, routes)) is not None:
            rows_by_bar[bar_indexes[r['measure']]].append(r)
    raw_candidates = [c for n in clean['events'] if n['id'] not in superseded for c in precise._family_rows([n])]
    candidates = [r for c in raw_candidates if (r := locate(c, routes)) is not None]
    coarse = {(r['id'], r['family']): r['slot_tick'] for r in candidates}
    finer = [r for c in raw_candidates if (r := locate(c)) is not None
             and r['slot_tick'] != coarse.get((r['id'], r['family']))]
    coupled = precise._coupled_octaves(project(record, clock))

    def blocked(row):
        start = row['slot_tick']
        bar = bars[bar_indexes[row['measure']]]
        detail = metrics.get(row['measure'], {})
        if detail:
            detail = detail['halves'][int(start >= (bar['start_tick'] + bar['end_tick']) // 2)]
        low = detail.get('other_rms_db')
        return (low is not None and low <= SILENT_DB or blocked_onset(
            start, min(clock.total_ticks, start + row['length_tick']), row['start_us'], windows,
            protection, clock, quiet, terminal_us))

    matches, clarity, rejections = find_matches(bars, routes, halves, local, rows_by_bar, harmony, contours,
                                               metrics, windows, protection, clock, legacy=legacy)
    events, noisy, variations, rejected, links = recover(matches, bars, independent, candidates + finer, contours, clarity,
                                                        windows, protection, clock, quiet, terminal_us, harmony, coupled,
                                                        legacy=legacy, rejected_units=rejections)
    kept_variations = {r['observation_ref']: r for r in variations}
    for row in rejections:
        if row['rejected_reason'] == 'preserved_variation' and row['observation_ref'] not in noisy:
            kept_variations.setdefault(row['observation_ref'], dict(
                observation_ref=row['observation_ref'], measure=row['measure'], start_tick=row['start_tick'],
                pitch=row['pitch'], phrase_match_id=None, target_state='preserved_variation'))
    variations = list(kept_variations.values())
    def blocked_connection(left, right):
        a, b = left['slot_tick'], right['slot_tick']
        return (blocked(right) or precise._inside(windows, a) is not precise._inside(windows, b)
                or blocked_onset(a, b + 1, left['start_us'], windows, protection, clock, quiet, terminal_us))

    direct = list(articulation.direct_connections(independent, candidates, probes, coupled, blocked_connection,
                                                   legacy=legacy, bars={b['number']: b for b in bars}, contours=contours))
    legato = articulation.attach(independent, candidates, events, links, direct, bars, contours,
                                 matches, probes, windows, protection, clock, quiet, terminal_us, set(noisy),
                                 legacy=legacy, disputes=disputed_slots(rejections))
    repeated = {ref for event in events for ref in event['target_observation_refs']}
    guitar_onsets = [dict(observation_ref=r['id'], measure=r['measure'], pitch=r['pitch'], start_tick=r['slot_tick'],
                          end_tick=min(clock.total_ticks, r['slot_tick'] + r['length_tick']),
                          source_start_us=r['start_us'], source_end_us=r['end_us']) for r in independent]
    alignments = [dict(observation_ref=r['id'], family=r['family'], measure=r['measure'], start_tick=r['slot_tick'],
                       source_start_us=r['start_us']) for n in attacks + guitar if (r := locate(n, routes)) is not None
                  and recording_bar_position(bars, starts, clock, r['start_us'])[0] != bar_indexes[r['measure']]]
    alignments = list({(r['observation_ref'], r['family']): r for r in alignments}.values())
    for event in events:
        i = bar_indexes[event['measure']]
        route = routes[i]
        if route['picking_grid'] == GRID and recovery_grid(bars[i], event['start_tick']) == FINE_GRID:
            route.update(pass1_picking_grid=GRID, picking_grid=FINE_GRID)
    return sealed(version=VERSION, weights=WEIGHTS, clock_digest=_digest(vocal['timing']),
                  **({} if legacy else {'verification_timing': deepcopy(vocal['timing'])}),
                  acoustic_digest=feature.get('digest'), effective_sections=effective, tail_attacks=tail,
                  rhythm_attacks=rhythm, cadence_heads=cadence, terminal_start_tick=terminal,
                  terminal_start_us=terminal_us, voice=voice, breaths=breaths, structure=structure, gate=windows,
                  attacks=sorted(attack_ids), guitar_attacks=sorted(r['id'] for r in independent),
                  guitar_onsets=guitar_onsets, bar_alignments=alignments, repeated_support=sorted(repeated),
                  resolved_events=resolved, superseded_events=superseded, bars=routes, halves=halves, phrases=phrases,
                  picking_phrases=[[bars[i]['number'] for i in phrase] for phrase in picking],
                  suppressed_ghosts=ghosts, phrase_matches=matches, unit_clarity=clarity,
                  recovery_events=sorted(events, key=lambda r: (r['start_tick'], r['pitch'], r['id'])),
                  replaced_noisy_ids=noisy, preserved_variations=variations, recovery_rejections=rejections + rejected,
                  legato_candidates=legato, recovery_protection=protection,
                  **({'harmonic_activity': activity} if recover_harmonic else {}))


def _require(condition, field):
    if not condition:
        raise ValueError(f'协议 8 共享计划 {field} 无效')


def _refs(values, available, field, *, nonempty=False):
    _require(isinstance(values, list) and (values or not nonempty)
             and all(type(ref) is int and ref in available for ref in values)
             and len(set(values)) == len(values), field)
    return set(values)


def _interval(a, z, lower, upper):
    return type(a) is int and type(z) is int and lower <= a < z <= upper


def _probe_clock_from_slices(bars, features):
    """Timing fallback for packets written before the exact verification clock was stored."""
    points = {}
    for bar, evidence in zip(bars, features['bar_metrics'], strict=True):
        if 'slice_edges_us' not in evidence:
            return None
        a, z = bar['start_tick'], bar['end_tick']
        for i, us in enumerate(evidence['slice_edges_us']):
            points[a+(z-a)*i/SLICES] = us/US
    ticks, seconds = zip(*sorted(points.items()))
    _require(all(a < b for a, b in zip(seconds, seconds[1:])), 'phrase_matches.clock')
    return SimpleNamespace(seconds=lambda t: float(np.interp(t, ticks, seconds)),
                           tick=lambda s: float(np.interp(s, seconds, ticks)))


def _counted_texture(plan, bars, record, quiet, clock):
    """Reproject observed families for clarity, retaining plausible early bar assignments."""
    starts = [b['start_tick'] for b in bars]
    aligned = {(r['observation_ref'], r['family']): (r['measure'], r['start_tick']) for r in plan['bar_alignments']}
    projected = defaultdict(list)
    for row in precise.event_rows(dict(observations=record, plan=plan), clock):
        us = row['start_us']
        if not precise.within_recording(us, quiet, plan['terminal_start_us']):
            continue
        key = row['id'], row['family']
        strings = row['family'] == 'strings_ensemble'
        if key in aligned:
            measure, tick = aligned[key]
            projected[measure].append((tick, strings, False))
            continue
        i, raw = recording_bar_position(bars, starts, clock, us)
        if i is None:
            continue
        b = bars[i]
        early = (i+1 < len(bars) and 0 < starts[i+1]-raw <= 20+1e-7
                 and 0 < round(clock.seconds(starts[i+1])*US)-us <= 35_000
                 and not blocked_onset(starts[i+1], starts[i+1]+1, us, plan['gate'],
                                       plan['recovery_protection'], clock, quiet, plan['terminal_start_us']))
        # The packet records alignments for accepted attacks. An unclaimed
        # observation near a barline can contribute to either adjacent unit.
        if early:
            projected[bars[i+1]['measure']].append((starts[i+1], strings, True))
        projected[b['measure']].append((grid_slot(b, raw, b.get('pass1_picking_grid', b['picking_grid'])),
                                        strings, early))
    return projected


def _checked_units(plan, bars, guitar_rows, features, contours, clock, record, *, legacy):
    """Recreate the measured units before accepting any donor or conflict record."""
    saved = {(r['start_tick'], r['end_tick']): r for r in plan['unit_clarity']}
    _require(len(saved) == len(plan['unit_clarity']), 'phrase_matches.unit_ranges')
    acoustic = {r['measure']: r for r in features['bar_metrics']}
    halves = {(r['start_tick'], r['end_tick']): r for r in plan['halves']}
    timeline = {b['number']: b for b in clock.project['timing']['measure_timeline']} if clock is not None else {}
    texture = _counted_texture(plan, list(bars.values()), record, record['quiet_us'], clock) if clock and not legacy else None
    notes = defaultdict(list)
    for row in guitar_rows.values():
        notes[row['measure']].append(row)
    units = {}
    for index, route in enumerate(bars.values()):
        n, a, z = (route[k] for k in ('measure', 'start_tick', 'end_tick'))
        whole = saved[a, z]
        bar = timeline[n] if clock is not None else dict(
            number=n, start_tick=a, end_tick=z, meter=whole['meter'], pickup=whole['pickup'])
        _require((a, z) == (bar['start_tick'], bar['end_tick']), 'phrase_matches.unit_ranges')
        harmony = [(h['relative_tick'], h['end_relative_tick'], h['root_pc'], h['bass_pc'], h['quality_class'])
                   for h in whole['harmony']]
        stop = 0
        for l, r, root, bass, quality in harmony:
            _require(l == stop and _interval(l, r, 0, z-a)
                     and ((root, bass, quality) == (None, None, None)
                          or type(root) is int and type(bass) is int and 0 <= root < 12 and 0 <= bass < 12
                          and quality in ('major', 'minor', 'sus', 'augmented', 'diminished')),
                     'phrase_matches.harmony')
            stop = r
        _require(stop == z-a, 'phrase_matches.harmony')
        mid, metric = (a+z)//2, acoustic[n]
        for (x, y), grain in sorted(unit_spans(bar, harmony).items()):
            unit = saved[x, y]
            _require((unit['measure'], unit['grain'], unit['relative_tick'], unit['duration_ticks'],
                      list(unit['meter']), unit['pickup']) ==
                     (n, grain, x-a, y-x, list(bar['meter']), bool(bar.get('pickup'))), 'phrase_matches.unit_ranges')
            segments = [(max(a+l, x)-x, min(a+r, y)-x, root, bass, quality)
                        for l, r, root, bass, quality in harmony if a+l < y and x < a+r]
            expected = [dict(relative_tick=l, end_relative_tick=r, root_pc=root, bass_pc=bass, quality_class=quality)
                        for l, r, root, bass, quality in segments]
            _require(unit['harmony'] == expected, 'phrase_matches.harmony')
            detail = metric['halves'][int(x >= mid)] if grain != 'bar' and (y <= mid or x >= mid) else metric
            measure_route = halves.get((x, y), route)
            guitar = distinct_attacks(r for r in notes[n] if x <= r['slot_tick'] < y)
            _require(0 <= unit['strings_share'] <= 1, 'phrase_matches.donor_clarity')
            if texture is not None:
                certain, strings, maybe_strings, maybe_other = 0, 0, 0, 0
                for tick, is_string, optional in texture[n]:
                    if x <= tick < y:
                        if optional:
                            maybe_strings += is_string
                            maybe_other += not is_string
                        else:
                            certain += 1
                            strings += is_string
                low = strings / max(1, certain+maybe_other)
                high = (strings+maybe_strings) / max(1, certain+maybe_strings)
                _require(round(low, 4) <= unit['strings_share'] <= round(high, 4), 'phrase_matches.strings_share')
            clarity = _clarity(guitar, (), measure_route, detail, x, y, beat_ticks(bar['meter']),
                               strings_share=unit['strings_share'], legacy=legacy)
            blocked = unit_block(x, y, detail, plan['gate'], plan['recovery_protection'])
            if blocked or route.get('confirmed_strum'):
                clarity['clear'] = False
            _require((legacy or unit['clear'] == clarity['clear'])
                     and clarity['clear_onsets'] == unit['clear_onsets'] and clarity['onsets'] == unit['onsets']
                     and abs(clarity['clarity_score'] - unit['clarity_score']) <= .00011,
                     'phrase_matches.donor_clarity')
            matrix = contours.get(n)
            units[x, y] = Unit(index, bar, x, y, grain, unit_signature(bar, x, y, segments), segments,
                               guitar, matrix[:, _local_slices(bar, x, y)] if matrix is not None else None,
                               clarity, blocked or ('confirmed_strum' if route.get('confirmed_strum') else None))
    _require(units.keys() == saved.keys(), 'phrase_matches.unit_ranges')
    return units


def _validate_disputes(units, rejections, clock):
    expected = {}
    for bounds, pairs in local_options(units.values(), clock):
        _, peers, ticks = competing_donors(pairs[0][1], pairs)
        if ticks:
            expected[bounds] = pairs[0][1].measure, sorted(d.measure for d in peers), sorted(ticks)
    observed = {}
    for row in rejections:
        if row['rejected_reason'] != 'conflicting_clear_peers' or 'disputed_ticks' not in row:
            continue
        bounds = row['start_tick'], row['end_tick']
        _require(bounds not in observed, 'phrase_matches.disputed_ticks')
        observed[bounds] = row['measure'], row['peers'], row['disputed_ticks']
    _require(observed == expected, 'phrase_matches.disputed_ticks')
    return disputed_slots(rejections)


def _validate_matches(matches, bars, onsets, noisy, units, clock):
    by_id, target_ranges = {}, []
    edges = []
    for match in matches:
        ident, pairs, level, transpose = match['id'], match['pairs'], match['granularity'], match['transpose']
        _require(isinstance(ident, str) and ident.startswith('match_') and ident not in by_id
                 and isinstance(pairs, list) and pairs and level in ('phrase', 'bar', 'half', 'chord')
                 and (len(pairs) >= 2 if level == 'phrase' else len(pairs) == 1)
                 and type(transpose) is int and -6 <= transpose <= 6 and (not transpose or level == 'phrase')
                 and match['relation_kind'] == ('transposed_phrase' if transpose else 'exact_phrase'
                                               if level == 'phrase' else 'same_pattern'), 'phrase_matches')
        by_id[ident] = match
        last_d = last_t = None
        for pair in pairs:
            d, t = bars[pair['donor_measure']], bars[pair['target_measure']]
            a, z, x, y = (pair[k] for k in ('donor_start_tick', 'donor_end_tick', 'target_start_tick', 'target_end_tick'))
            _require(_interval(a, z, d['start_tick'], d['end_tick']) and _interval(x, y, t['start_tick'], t['end_tick'])
                     and z - a == y - x and (z <= x or y <= a)
                     and (last_d is None or (a, x) == (last_d, last_t)), 'phrase_matches.tick_ranges')
            _require(not any(lo < y and x < hi for lo, hi in target_ranges), 'phrase_matches.target_overlap')
            target_ranges.append((x, y))
            edges.append(((a, z), (x, y)))
            last_d, last_t = z, y
            refs = _refs(pair['donor_observation_refs'], onsets, 'phrase_matches.donor_observation_refs', nonempty=True)
            _require(not refs & noisy and all(onsets[r]['measure'] == pair['donor_measure']
                     and a <= onsets[r]['start_tick'] < z for r in refs), 'phrase_matches.donor_observation_refs')
            donor, target = units[a, z], units[x, y]
            _require(donor.clarity['clear'] and not donor.blocked and not target.blocked
                     and refs == {r['id'] for r in donor.guitar}
                     and abs(donor.clarity['clarity_score'] - pair['donor_clarity']) <= .00011
                     and abs(target.clarity['clarity_score'] - pair['target_clarity']) <= .00011,
                     'phrase_matches.donor_clarity')
            _require(bool(transpose) or donor.signature == target.signature, 'phrase_matches.harmony')
            # Same-harmony candidates share the earlier unit's acoustic comparison.
            earlier, later = (target, donor) if not transpose and x < a else (donor, target)
            proof = _compare(earlier, later, clock, transpose)
            _require(all(isfinite(pair[k]) and 0 <= pair[k] <= 1 for k in ('donor_clarity', 'target_clarity'))
                     and proof is not None and proof == pair['evidence'], 'phrase_matches.evidence')
        _require(pairs[-1]['donor_end_tick'] <= pairs[0]['target_start_tick']
                 or pairs[-1]['target_end_tick'] <= pairs[0]['donor_start_tick'], 'phrase_matches.overlap')
    _require(not match_has_cycle(edges), 'phrase_matches.cycle')
    return by_id


def _validate_recovery(plan, observations, bars, onsets, matches, noisy, clock, quiet, units, contours, disputes,
                       *, legacy=False):
    handled, used_slots, events = set(), set(), {}
    score_end = plan['gate'][-1]['end_tick']
    for event in plan['recovery_events']:
        ident, pitch, origin = event['id'], event['pitch'], event['origin']
        a, z = event['start_tick'], event['end_tick']
        bar = bars[event['measure']]
        relative = a - bar['start_tick']
        piece = a, pitch
        _require(type(pitch) is int and 0 <= pitch <= 127 and type(event['relative_tick']) is int
                 and event['relative_tick'] == relative and ident == f"rec_{event['measure']}_{relative}_{pitch}"
                 and ident not in events and piece not in used_slots and relative >= 0 and a < bar['end_tick']
                 and _interval(a, z, 0, score_end) and event['transpose'] == 0
                 and event['technique_candidate'] in (None, 'hammer_on', 'pull_off', 'slide')
                 and origin in ('phrase_copy', 'weak_guitar_rescue', 'reattributed_obs'), 'recovery_events')
        _require(a not in disputes.get(event['measure'], ()), 'recovery_events.disputed_ticks')
        _require(not any(n['start_tick'] == a and n['pitch'] == pitch and r not in noisy for r, n in onsets.items()),
                 'recovery_events.duplicate_onset')
        _require(bar['picking_grid'] in (GRID, FINE_GRID) and relative % bar['picking_grid'] == 0,
                 'recovery_events.picking_grid')
        used_slots.add(piece)
        donor = _refs(event['donor_observation_refs'], onsets, 'recovery_events.donor_observation_refs', nonempty=True)
        target = _refs(event['target_observation_refs'], observations, 'recovery_events.target_observation_refs')
        _require(not donor & noisy and not target & (handled | onsets.keys() | noisy)
                 and all(onsets[r]['measure'] == event['donor_measure']
                 for r in donor), 'recovery_events.observation_refs')
        handled.update(target)
        match_id = event['phrase_match_id']
        if match_id is None:
            _require(event['target_state'] == 'weak_legato' and origin == 'weak_guitar_rescue' and len(donor) == 1
                     and event['technique_candidate'] is not None, 'recovery_events.weak_legato')
        else:
            match = matches[match_id]
            _require(match['transpose'] == 0, 'recovery_events.transpose')
            pair = next((p for p in match['pairs'] if p['target_measure'] == event['measure']
                         and p['target_start_tick'] <= a < p['target_end_tick']), None)
            _require(pair is not None and pair['donor_measure'] == event['donor_measure']
                     and donor <= set(pair['donor_observation_refs']) and event['target_state'] == 'masked',
                     'recovery_events.phrase_match_id')
            offset = pair['target_start_tick'] - pair['donor_start_tick']
            _require(all(onsets[r]['pitch'] == pitch and onsets[r]['start_tick'] + offset == a for r in donor),
                     'recovery_events.donor_slot')
        if origin == 'phrase_copy':
            _require(not target and event['source_start_us'] is None
                     and all(z == min(score_end, a + onsets[r]['end_tick'] - onsets[r]['start_tick']) for r in donor),
                     'recovery_events.phrase_copy')
            unit = units[pair['target_start_tick'], pair['target_end_tick']]
            matrix = contours.get(event['measure'])
            _require(copy_has_support(matrix, unit.bar, a, pitch,
                                      masked=masked_unit(unit.clarity, legacy=legacy), legacy=legacy),
                     'recovery_events.phrase_copy_pitch')
        else:
            _require(len(target) == 1 and type(event['source_start_us']) is int, 'recovery_events.source_start_us')
            original = observations[next(iter(target))]
            families = ('guitar',) if origin == 'weak_guitar_rescue' else REASSIGNABLE
            _require(original['pitch'] == pitch and any(r['family'] in families and r['start_us'] == event['source_start_us']
                     for r in precise._family_rows([original])), 'recovery_events.source_family')
            if origin == 'reattributed_obs':
                _require(pair['evidence']['method'] == 'acoustic_cqt', 'recovery_events.reattributed_obs')
        if clock is not None:
            source = event['source_start_us'] if target else round(clock.seconds(a) * US)
            _require(blocked_onset(a, z, source, plan['gate'], plan['recovery_protection'], clock,
                                   quiet, plan['terminal_start_us']) is None, 'recovery_events.gate')
        else:
            window = precise._inside(plan['gate'], a)
            _require(window is not None and window['state'] == 'active' and not any(
                r['start_tick'] < z and a < r['end_tick'] for r in plan['recovery_protection']), 'recovery_events.gate')
        events[ident] = event
    _require(_refs(plan['repeated_support'], observations, 'repeated_support') == handled, 'repeated_support')
    return events


def _validate_legato(candidates, onsets, events, probes, matches, observations, bars, contours, *, legacy=False):
    notes = onsets | events
    edges = {}
    claimed = set()
    for row in candidates:
        a, b, kind = row['from_ref'], row['to_ref'], row['kind']
        left, right = notes[a], notes[b]
        delta = right['pitch'] - left['pitch']
        _require(row['id'] == f'legato_{a}_{b}' and b not in claimed and a != b and kind in articulation.KINDS
                 and isfinite(row['confidence']) and 0 < row['confidence'] <= 1
                 and left['start_tick'] < right['start_tick'] and row['measure'] == right['measure']
                 and (row['from_pitch'], row['to_pitch']) == (left['pitch'], right['pitch'])
                 and 1 <= abs(delta) <= 4 and (kind != 'hammer_on' or 1 <= delta <= 3)
                 and (kind != 'pull_off' or -3 <= delta <= -1), 'legato_candidates')
        edges[row['id']] = row
        claimed.add(b)
    for row in candidates:
        proof = row['evidence']
        a, b = row['from_ref'], row['to_ref']
        if proof['method'] == 'pair_probe':
            targets = events[b]['target_observation_refs'] if b in events else [b]
            probe = probes.get((a, targets[0])) if targets else None
            _require(a in onsets and probe is not None and proof == dict(probe, method='pair_probe'),
                     'legato_candidates.pair_probe')
            left = onsets[a]
            anchor = dict(start_us=left['source_start_us'], end_us=left['source_end_us'], slot_tick=left['start_tick'])
            right = notes[b]
            peak = None
            if b in onsets:
                target = dict(start_us=right['source_start_us'], slot_tick=right['start_tick'])
            else:
                observed = next((r for r in precise._family_rows([observations[targets[0]]]) if r['family'] == 'guitar'),
                                None)
                _require(observed is not None, 'legato_candidates.weak_observation')
                target = dict(observed, slot_tick=right['start_tick'])
                peak = articulation.weak_pitch_peak(contours.get(right['measure']), bars[right['measure']], target)
            _require(articulation.connection_kind(probe, anchor, target, confirmed=b in onsets, legacy=legacy,
                                                  spectral_peak=peak)
                     == (row['kind'], row['confidence']), 'legato_candidates.pair_probe')
            if b in events and events[b]['phrase_match_id'] is None:
                _require(events[b]['donor_observation_refs'] == [a], 'legato_candidates.donor')
        elif proof['method'] == 'phrase_copy':
            donor = edges[proof['donor_legato_id']]
            match_id = proof['phrase_match_id']
            linked = [r for r in (a, b) if r in events and events[r]['origin'] == 'phrase_copy']
            _require(match_id in matches and linked and all(events[r]['phrase_match_id'] == match_id for r in linked)
                     and donor['evidence']['method'] == 'pair_probe' and donor['kind'] == row['kind'] != 'pluck'
                     and proof['donor_observation_refs'] == [donor['from_ref'], donor['to_ref']]
                     and donor['from_ref'] in onsets and donor['to_ref'] in onsets
                     and 30_000 <= proof['target_ioi_us'] <= 320_000 and abs(proof['target_gap_us']) <= 90_000,
                     'legato_candidates.phrase_copy')
            if 'pluck_transient_ratio' in proof:
                ratio = proof['pluck_transient_ratio']
                _require(type(ratio) in (int, float) and ratio == donor['evidence']['pluck_transient_ratio'],
                         'legato_candidates.donor_transient')
            match = matches[match_id]
            _require(match['transpose'] == 0 and all(any(
                ref in pair['donor_observation_refs'] and notes[target]['measure'] == pair['target_measure']
                and notes[target]['start_tick'] - pair['target_start_tick'] == onsets[ref]['start_tick'] - pair['donor_start_tick']
                for pair in match['pairs']) for ref, target in zip(proof['donor_observation_refs'], (a, b))),
                'legato_candidates.phrase_match_slots')
        else:
            raise ValueError('协议 8 连音证据类型无效')
    techniques = {r['to_ref']: r['kind'] for r in edges.values()}
    _require(all(event['technique_candidate'] == techniques.get(ident) for ident, event in events.items()),
             'recovery_events.technique_candidate')


def validate_plan(plan, record, features, vocal=None):
    """Validate protocol 8 structure and provenance after the enclosing digest checks."""
    try:
        legacy = features['version'] == LEGACY_FEATURE_VERSION
        bars = {b['measure']: b for b in plan['bars']}
        observations = {r['id']: r for r in record['events']}
        _require(len(observations) == len(record['events']) and all(type(r) is int for r in observations), 'observations')
        _require(len(bars) == len(plan['bars']) and all(type(n) is int for n in bars), 'bars')
        validate_acoustic_v311(features, record, plan['clock_digest'], bars)
        _require(plan['acoustic_digest'] == features['digest'], 'acoustic_digest')
        attacks = _refs(plan['attacks'], observations, 'attacks')
        guitar = _refs(plan['guitar_attacks'], observations, 'guitar_attacks')
        removed = _refs(plan['superseded_events'], observations, 'superseded_events')
        noisy = _refs(plan['replaced_noisy_ids'], observations, 'replaced_noisy_ids')
        _require(not removed & (attacks | guitar | noisy), 'superseded_events')
        updates = {r['id']: r for r in plan['resolved_events']}
        _require(len(updates) == len(plan['resolved_events']) and updates.keys() <= observations.keys()
                 and not removed & updates.keys(), 'resolved_events')
        for ref, row in updates.items():
            if 'alternate_of' in row:
                primary = row['alternate_of']
                _require(primary in updates and 'alternate_of' not in updates[primary] and ref not in attacks
                         and observations[ref]['pitch'] == observations[primary]['pitch'], 'resolved_events.alternate_of')
        _require(all(isinstance(p, list) and p and set(p) <= bars.keys() for p in plan['picking_phrases']), 'picking_phrases')
        end = plan['bars'][-1]['end_tick']
        timing = plan.get('verification_timing')
        if timing is not None:
            _require(_digest(timing) == plan['clock_digest'], 'verification_timing')
        clock = (SongClock(vocal) if vocal is not None else
                 SongClock(dict(timing=timing, statistics=dict(bar_ticks=1, total_ticks=end))) if timing else None)
        score_bars = list(bars.values())
        starts = [b['start_tick'] for b in score_bars]
        _require(type(plan['terminal_start_us']) is int and type(plan['terminal_start_tick']) is int
                 and 0 <= plan['terminal_start_tick'] <= end, 'terminal_start_tick')
        for field in ('bars', 'gate'):
            stop = 0
            for region in plan[field]:
                _require(region['start_tick'] == stop and _interval(stop, region['end_tick'], 0, end), field)
                stop = region['end_tick']
            _require(stop == end, field)
        _require(all(r['state'] in ('active', 'ambient_rest', 'ringout') for r in plan['gate']), 'gate.state')
        for region in plan['recovery_protection']:
            _require(_interval(region['start_tick'], region['end_tick'], 0, end) and region['reason'] in (
                'ambient_rest', 'ringout', 'quiet', 'guitar_exit', 'protected', 'confirmed_strum', 'different_texture'),
                'recovery_protection')

        def resolved_row(ref):
            return dict(observations[ref], **updates.get(ref, {}))

        onsets, guitar_rows, misaligned = {}, {}, set()
        for note in plan['guitar_onsets']:
            ref = note['observation_ref']
            bar = bars[note['measure']]
            observed = precise.original_candidate(resolved_row(ref), 'guitar')
            _require(ref in guitar and ref not in onsets and observed is not None
                     and (note['pitch'], note['source_start_us'], note['source_end_us']) == (
                         observed['pitch'], observed['start_us'], observed['end_us'])
                     and _interval(note['start_tick'], note['end_tick'], bar['start_tick'], end)
                     and note['start_tick'] < bar['end_tick'], 'guitar_onsets')
            grid = bar.get('pass1_picking_grid', bar['picking_grid'])
            _require(grid in (GRID, FINE_GRID) and (note['start_tick'] - bar['start_tick']) % grid == 0,
                     'guitar_onsets.picking_grid')
            if clock is not None:
                i, raw = recording_bar_position(score_bars, starts, clock, observed['start_us'])
                if i is not None and score_bars[i] is bar:
                    _require(note['start_tick'] == grid_slot(bar, raw, grid), 'guitar_onsets.quantized_slot')
                else:
                    _require(i is not None and i+1 < len(score_bars) and score_bars[i+1] is bar,
                             'guitar_onsets.quantized_slot')
                    misaligned.add((ref, 'guitar'))
            onsets[ref] = note
            guitar_rows[ref] = dict(observed, slot_tick=note['start_tick'], measure=note['measure'])
        _require(onsets.keys() == guitar, 'guitar_onsets.refs')
        aligned = set()
        for row in plan['bar_alignments']:
            ref, family = row['observation_ref'], row['family']
            observed = precise.original_candidate(resolved_row(ref), family)
            _require(ref in attacks | guitar and (ref, family) not in aligned and observed is not None
                     and row['start_tick'] == bars[row['measure']]['start_tick']
                     and row['source_start_us'] == observed['start_us'], 'bar_alignments')
            if clock is not None:
                i, raw = recording_bar_position(score_bars, starts, clock, row['source_start_us'])
                _require(i is not None and i+1 < len(score_bars)
                         and score_bars[i+1]['measure'] == row['measure']
                         and 0 < row['start_tick'] - raw <= 20 + 1e-7
                         and 0 < round(clock.seconds(row['start_tick']) * US) - row['source_start_us'] <= 35_000,
                         'bar_alignments.source_time')
            aligned.add((ref, family))
            if family == 'guitar' and ref in onsets:
                _require(all(row[k] == onsets[ref][k] for k in ('measure', 'start_tick', 'source_start_us')),
                         'bar_alignments.guitar_onset')
        _require(misaligned <= aligned, 'bar_alignments.missing_guitar_onset')
        ghosts = set()
        for r in plan['suppressed_ghosts']:
            ref, held, family = r['id'], r['held_ref'], r['family']
            ghost = next((n for n in precise._family_rows([observations[ref]]) if n['family'] == family), None)
            predecessor = next((n for n in precise._family_rows([observations[held]]) if n['family'] == family), None)
            _require((ref, family) not in ghosts and ghost is not None and predecessor is not None and ref != held
                     and family in precise.TARGETS and r['reason'] == 'sustained_same_pitch'
                     and ghost['pitch'] == r['pitch'] == predecessor['pitch']
                     and predecessor['start_us'] <= r['start_us'] == ghost['start_us'] <= predecessor['end_us'] + precise.ATTACK_US
                     and r['held_end_us'] == predecessor['end_us'] and r['rise_db'] == ghost['rise_db']
                     and r['rise_db'] < (-1 if family == 'guitar' else -4)
                     and (ref in removed or precise.original_candidate(resolved_row(ref), family) is None), 'suppressed_ghosts')
            ghosts.add((ref, family))
        contours = bar_contours(features)
        units = _checked_units(plan, bars, guitar_rows, features, contours, clock, record, legacy=legacy)
        pairing_clock = clock or _probe_clock_from_slices(score_bars, features)
        disputes = {} if legacy else _validate_disputes(units, plan['recovery_rejections'], pairing_clock)
        matches = _validate_matches(plan['phrase_matches'], bars, onsets, noisy, units, pairing_clock)
        events = _validate_recovery(plan, observations, bars, onsets, matches, noisy, clock, record['quiet_us'],
                                    units, contours, disputes, legacy=legacy)
        probes = {(r['from_id'], r['to_id']): r for r in features['pair_probes']}
        _validate_legato(plan['legato_candidates'], onsets, events, probes, matches, observations,
                         {u.measure: u.bar for u in units.values()}, contours, legacy=legacy)
        for r in plan['preserved_variations']:
            ref = r['observation_ref']
            local = (not legacy and r['phrase_match_id'] is None and any(
                evidence['rejected_reason'] == 'preserved_variation' and evidence.get('observation_ref') == ref
                and (donor := guitar_rows.get(evidence['comparison_ref'])) is not None
                and donor['pitch'] != r['pitch'] and clear_attack(donor) and clear_attack(guitar_rows[ref])
                and donor['slot_tick'] - evidence['donor_start_tick'] == r['start_tick'] - evidence['target_start_tick']
                for evidence in plan['recovery_rejections']))
            _require(ref in onsets and ref not in noisy and r['target_state'] == 'preserved_variation'
                     and (r['phrase_match_id'] in matches or local) and r['pitch'] == onsets[ref]['pitch']
                     and r['measure'] == onsets[ref]['measure'] and r['start_tick'] == onsets[ref]['start_tick'],
                     'preserved_variations')
        for name in ('unit_clarity', 'recovery_rejections'):
            _require(isinstance(plan[name], list) and all(r['measure'] in bars for r in plan[name]), name)
    except (IndexError, KeyError, TypeError, StopIteration) as exc:
        raise ValueError('协议 8 共享计划结构或观测引用不符') from exc
