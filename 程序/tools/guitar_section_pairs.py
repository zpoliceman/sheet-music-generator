"""Choose one repeatable two-string attack for a sung section, using the recorded harmony."""
from copy import deepcopy
from itertools import groupby

from accompaniment_arrange import TUNING
from guitar_complete_grip_motion import derive as motion_plan
from guitar_grip_policy import grip_position_path
from guitar_harmony_coverage import assess, source_candidates
from guitar_readable_arrangement import measure_timeline


def section_pairs(section):
    first = section.get('paired_pluck')
    return ([first] if first else []) + section.get('additional_paired_plucks', [])


def add_section_pairs(project, audit, *, fill_remaining=False):
    guitar = project['arrangements']['guitar']
    vocal = project['accepted_vocal_project']
    charts = guitar['fingering_diagrams']
    notes = guitar['notes']
    note_at = {n['start_tick']: n for n in notes if n.get('stable_vocal_pattern_id') and not n.get('section_paired_pluck')}
    attacks = {e['start_tick']: e for e in guitar['attack_events']}
    windows = {w['chord_id']: w for w in assess(project)['windows']}
    supported = source_candidates(project)
    bars = measure_timeline(vocal)
    existing_ids = {n['id'] for n in notes}
    reviewed = [(r['start_tick'],r['end_tick']) for r in guitar.get('song_chord_changes',[]) if r['basis']=='player_requested']
    changed = {}
    for section in guitar['section_patterns']['sections']:
        numbers = section['arranged_measures']
        if len(numbers) < 2:
            continue
        candidates = []
        step = section['step_ticks']
        for slot in range(len(section['tokens'])):
            offsets = [bars[n - 1]['start_tick'] + slot*step for n in numbers]
            primary = [note_at.get(t) for t in offsets]
            if not fill_remaining and any(n is None for n in primary):
                continue
            shapes = [next((d for d in charts if d['start_tick'] <= t < d['end_tick']), None) for t in offsets]
            if not fill_remaining and any(not d or not d.get('stable_vocal_shape_key') for d in shapes):
                continue
            for string in range(1, 6):
                available = []
                for number, note, chart in zip(numbers, primary, shapes):
                    if not note or not chart or not chart.get('stable_vocal_shape_key'):
                        continue
                    if fill_remaining:
                        occupied = [p['slot'] for p in section_pairs(section) if number in p['measures']]
                        if (len(occupied) >= 2 or any(abs(slot-other)*step < 480 for other in occupied)
                                or any(a <= note['start_tick'] < b for a,b in reviewed)):
                            continue
                    fret = chart['frets'].get(str(string))
                    if fret is None or string == note['string'] or note['end_tick'] > chart['end_tick']:
                        continue
                    pitch = TUNING[string] + chart['capo'] + fret
                    chord_id = note['chord_id']
                    row = windows.get(chord_id)
                    if row is None:
                        continue
                    # In surrounding bars an already sounding chord tone can be repeated.
                    # A disputed new extension must not motivate a change to the pattern.
                    allowed = supported.get(chord_id, {}).get('common_pitch_classes', [])
                    if pitch % 12 not in allowed and pitch % 12 not in row['actual_pitch_classes']:
                        continue
                    gain = pitch % 12 in row['missing_pitch_classes'] and pitch % 12 in allowed
                    available.append((number, note, chart, fret, pitch, gain))
                # Keep the same pair on the same beat throughout a continuous run.
                for _, group in groupby(enumerate(available), key=lambda entry: entry[1][0]-entry[0]):
                    run = [entry for _, entry in group]
                    gains = [entry for entry in run if entry[-1]]
                    if not any(b[0]-a[0] <= 2 and a[1]['chord_id'] != b[1]['chord_id'] for a,b in zip(gains,gains[1:])):
                        continue
                    run = [r for r in run if gains[0][0]-1 <= r[0] <= gains[-1][0]+1]
                    score = (len({r[1]['chord_id'] for r in gains}), -len(run), -sum(abs(r[1]['string']-string) for r in run))
                    candidates.append((score, slot, string, run))
        if not candidates:
            continue
        _, slot, string, additions = max(candidates, key=lambda item: item[0])
        extras = []
        for _, primary, chart, fret, pitch, _ in additions:
            ident = primary['id'] + '_pair'
            if ident in existing_ids:
                raise ValueError('重复的吉他双音编号。')
            extra = {**primary, 'id': ident, 'role': 'harmony', 'velocity': 60,
                     'right_hand_token': str(string), 'section_paired_pluck': True,
                     'string': string, 'fret': fret, 'pitch_midi': pitch,
                     'finger': chart['fingers'].get(str(string), chart['fingers'].get(string, 0))}
            extras.append(extra)
        trial = {**guitar, 'notes': sorted(notes + extras, key=lambda n: (n['start_tick'],n['string'],n['id']))}
        check = grip_position_path(trial, vocal)
        if not check['valid']:
            continue
        notes = guitar['notes'] = trial['notes']
        existing_ids.update(n['id'] for n in extras)
        for extra in extras:
            event = attacks[extra['start_tick']]
            event['note_ids'].append(extra['id'])
            event['kind'] = 'pinch'
        guitar['hand_positions'] = check['positions']
        guitar['grip_hand_positions'] = deepcopy(check['positions'])
        guitar['grip_position_rate'] = check.get('max_frets_per_second', 0.)
        audit['hand_path'] = {k: v for k, v in check.items() if k != 'positions'}
        pair = {'slot': slot, 'string': string, 'measures': [r[0] for r in additions]}
        if section.get('paired_pluck'):
            section.setdefault('additional_paired_plucks', []).append(pair)
        else:
            section['paired_pluck'] = pair
        changed[section['id']] = section
        audit['new_vocal_notes'] += len(extras)
    if changed:
        guitar['complete_grip_motion'] = motion_plan(guitar)
        for adjustment in reversed(guitar.get('adjustments', [])):
            if adjustment['type'] == 'section_stable_vocal_patterns':
                adjustment['new_vocal_notes'] = audit['new_vocal_notes']
                break
        for group in (audit['sections'], guitar['readable_reuse']['rhythm_plans']):
            for section in group:
                if section['id'] in changed:
                    for field in ('paired_pluck', 'additional_paired_plucks'):
                        if field in changed[section['id']]:
                            section[field] = deepcopy(changed[section['id']][field])
    return bool(changed)

