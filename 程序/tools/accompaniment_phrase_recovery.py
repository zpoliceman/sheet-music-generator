"""Recover guitar onsets from directly verified pairs of frozen units."""
from collections import defaultdict

from accompaniment_observations_v38 import US
from accompaniment_plan_v39 import _inside, within_recording
from guitar_phrase_correspondence import clear_attack, contour_attack_support, contour_support

REASSIGNABLE = ('strings_ensemble', 'piano', 'bass')


def recovery_grid(bar, start):
    relative = start - bar['start_tick']
    if not 0 <= relative < bar['end_tick'] - bar['start_tick'] or relative % 60:
        return None
    return 60 if relative % 120 else 120


def blocked_onset(start, end, source_us, windows, protection, clock, quiet, terminal_us):
    slot_us = round(clock.seconds(start) * US)
    raw = start if source_us == slot_us else max(0, clock.tick(source_us / US))
    a, z = min(start, raw), max(end, raw)
    for row in protection:
        if row['start_tick'] < z and a < row['end_tick']:
            return row['reason']
    if (not within_recording(source_us, quiet, terminal_us)
            or not within_recording(slot_us, quiet, terminal_us)
            or any(x < clock.seconds(end) * US and min(source_us, clock.seconds(start) * US) < y
                   for x, y in quiet)):
        return 'quiet_or_terminal'
    first, last = _inside(windows, a), _inside(windows, max(start, raw))
    if first is None or first is not last or first['state'] != 'active':
        return first['state'] if first is not None and first['state'] != 'active' else 'outside_active_gate'
    return None


def recovered_event(target_bar, start, end, pitch, origin, donor, target, match_id, state):
    relative = start - target_bar['start_tick']
    measure = target_bar['number']
    return dict(id=f'rec_{measure}_{relative}_{pitch}', origin=origin, measure=measure,
                relative_tick=relative, start_tick=start, end_tick=end, pitch=pitch,
                donor_measure=donor['measure'], donor_observation_refs=[donor['id']],
                target_observation_refs=[target['id']] if target is not None else [],
                phrase_match_id=match_id, transpose=0, target_state=state,
                source_start_us=target['start_us'] if target is not None else None, technique_candidate=None)


def _strongest(rows):
    return max(rows, key=lambda r: (len(set(r['views'])), r['contrast_db'], r['rise_db'], -r['id']), default=None)


def _tone_support(row):
    return row['band_db'] > -86 and row['contrast_db'] >= 2.2 and row['end_us'] > row['start_us']


def disputed_slots(rejected_units):
    result = defaultdict(set)
    for row in rejected_units:
        if row['rejected_reason'] == 'conflicting_clear_peers':
            result[row['measure']].update(row.get('disputed_ticks', ()))
    return result


def copy_has_support(matrix, bar, start, pitch, *, masked, legacy=False):
    if contour_attack_support(matrix, bar, start, pitch):
        return True
    return masked and contour_support(matrix, bar, start, None if legacy else pitch) is True


def masked_unit(clarity, *, legacy=False):
    return (clarity['pad_share'] >= .30 or clarity['strings_share'] >= .35
            or (clarity['masking_ratio'] or 0.) >= .45 or legacy and clarity['vocal_mask'] >= .50)


def recover(matches, bars, independent, candidates, contours, unit_clarity, windows, protection,
            clock, quiet, terminal_us, harmony, coupled, *, legacy=False, rejected_units=()):
    """Use only Pass 1 observations for the donor notes and local comparisons."""
    by_ref = {r['id']: r for r in independent}
    by_measure = {b['number']: b for b in bars}
    clarity = {(r['start_tick'], r['end_tick']): r for r in unit_clarity}
    guitar_at = defaultdict(list)
    independent_slots = defaultdict(list)
    raw_at = defaultdict(list)
    for r in independent:
        guitar_at[r['measure']].append(r)
        independent_slots[r['measure'], r['slot_tick'], r['pitch']].append(r)
    for r in candidates:
        raw_at[r['measure']].append(r)
    events, replaced, variants, rejections, links = [], set(), {}, [], {}
    handled = set()
    disputes = disputed_slots(rejected_units)
    donor_refs = {ref for match in matches for pair in match['pairs'] for ref in pair['donor_observation_refs']}
    for match in matches:
        if match['transpose'] != 0:
            continue
        for pair in match['pairs']:
            measure = pair['target_measure']
            bar, matrix = by_measure[measure], contours.get(measure)
            a, z = pair['target_start_tick'], pair['target_end_tick']
            disputed_ticks = disputes[measure]
            acoustic = pair['evidence']['method'] == 'acoustic_cqt'
            target_clarity = clarity[a, z]
            roster = [r for r in guitar_at[measure] if a <= r['slot_tick'] < z]
            nearby = defaultdict(list)
            for r in raw_at[measure]:
                if a <= r['slot_tick'] < z:
                    nearby[r['slot_tick']].append(r)
            donors = [by_ref[ref] for ref in pair['donor_observation_refs']]
            offset = a - pair['donor_start_tick']
            pattern = defaultdict(set)
            for r in donors:
                pattern[r['slot_tick'] + offset].add(r['pitch'])
            pad, leader, strings = (target_clarity[k] for k in ('pad_share', 'leader', 'strings_share'))
            mask = target_clarity['masking_ratio'] or 0.
            degraded = (len(roster) < len(donors) or pad >= .25 or leader != 'guitar' or mask >= .50
                        or not legacy and strings >= .35)
            severe = max(pad, strings, mask) >= .50
            masked = masked_unit(target_clarity, legacy=legacy)

            for r in roster:
                if clear_attack(r) and r['pitch'] not in pattern.get(r['slot_tick'], ()):
                    variants[r['id']] = dict(observation_ref=r['id'], measure=measure, start_tick=r['slot_tick'],
                                              pitch=r['pitch'], phrase_match_id=match['id'],
                                              target_state='preserved_variation')

            for donor in donors:
                start, pitch = donor['slot_tick'] + offset, donor['pitch']
                key = match['id'], donor['id']
                same = [r for r in nearby[start] if r['pitch'] == pitch]
                keep = _strongest(independent_slots[measure, start, pitch])
                if keep:
                    links[key] = keep['id']
                    continue
                expected = donor['start_us'] + round((clock.seconds(start) - clock.seconds(donor['slot_tick'])) * US)
                supported = [r for r in same if r['id'] not in by_ref and r['id'] not in handled
                             and abs(r['start_us'] - expected) <= 42_000 and _tone_support(r) and not coupled(r)]
                weak = _strongest(r for r in supported if r['family'] == 'guitar')
                foreign = _strongest(r for r in supported if r['family'] in REASSIGNABLE)
                local = contour_support(matrix, bar, start)
                wrong = {r['id']: r for r in roster if r['slot_tick'] == start and r['pitch'] not in pattern[start]}
                noisy = set()
                if severe and len(wrong) == 1:
                    r = next(iter(wrong.values()))
                    isolated = not any(0 < abs(n['slot_tick'] - start) <= 60
                                       and n['pitch'] not in pattern.get(n['slot_tick'], ()) for n in roster)
                    if (r['id'] not in donor_refs and isolated and not clear_attack(r)
                            and (len(set(r['views'])) == 1 or r['rise_db'] < 1.5
                            or r['pitch'] % 12 not in harmony.pitches(start) and r['contrast_db'] < 4.5)):
                        noisy.add(r['id'])

                reason = None
                if start in disputed_ticks:
                    reason = 'conflicting_clear_peers'
                elif any(ref in variants for ref in wrong):
                    reason = 'preserved_variation'
                elif local is False:
                    reason = 'local_silence'
                elif weak is not None:
                    target, origin = weak, 'weak_guitar_rescue'
                elif any(r['family'] == 'guitar' and _tone_support(r) for r in same) or wrong.keys() - noisy:
                    reason = 'unresolved_local_guitar'
                elif foreign and acoustic and local:
                    target, origin = foreign, 'reattributed_obs'
                elif any(r['family'] in REASSIGNABLE for r in same):
                    reason = 'unverified_ownership'
                elif degraded and copy_has_support(matrix, bar, start, pitch, masked=masked, legacy=legacy):
                    target, origin = None, 'phrase_copy'
                else:
                    reason = 'insufficient_local_evidence'

                if reason is None and recovery_grid(bar, start) is None:
                    reason = 'unrepresentable_picking_grid'
                if reason is None:
                    length = (target['length_tick'] if target is not None else donor['length_tick'])
                    end = min(clock.total_ticks, start + length)
                    source_us = target['start_us'] if target is not None else round(clock.seconds(start) * US)
                    reason = blocked_onset(start, end, source_us, windows, protection, clock, quiet, terminal_us)
                    if reason is None:
                        event = recovered_event(bar, start, end, pitch, origin, donor, target, match['id'], 'masked')
                        links[key] = event['id']
                        events.append(event)
                        replaced.update(noisy)
                        if target is not None:
                            handled.add(target['id'])
                if reason is not None:
                    rejections.append(dict(measure=measure, start_tick=start, pitch=pitch,
                                           phrase_match_id=match['id'], rejected_reason=reason))
    return events, sorted(replaced), list(variants.values()), rejections, links
