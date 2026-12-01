"""在同一左手指型上补足原伴奏支持的音，保留低音、节奏和人工指定的弹法。"""
from collections import Counter, defaultdict
from copy import deepcopy

from accompaniment_arrange import TUNING
from guitar_complete_grip_motion import PROTECTED, derive, locked_note_ids
from guitar_grip_policy import grip_position_path
from guitar_harmony_coverage import assess, source_candidates
from guitar_readable_arrangement import measure_timeline


def _choose_slots(rows, slots, pitches):
    """同一段里，同一和弦在同一格共用一个弦号。每次换弦须净补音。"""
    counts = {key: Counter(row['played']) for key, row in rows.items()}
    choices = {}
    while True:
        best = None
        for slot, notes in slots.items():
            if slot in choices:
                continue
            old_string = notes[0][1]
            for string, pc in pitches.items():
                if string == old_string:
                    continue
                delta = defaultdict(Counter)
                for key, _, forbidden in notes:
                    if string in forbidden:
                        break
                    delta[key][pitches[old_string]] -= 1
                    delta[key][pc] += 1
                else:
                    full = gain = 0
                    for key, diff in delta.items():
                        row = rows[key]
                        before = counts[key]
                        after = before + diff
                        lost = (row['required'] & before.keys()) - after.keys()
                        added = (row['required'] & after.keys()) - before.keys()
                        if lost or not added <= row['supported']:
                            break
                        gain += len(added)
                        full += bool(added and row['required'] <= after.keys())
                    else:
                        if gain:
                            rank = (full, gain, -abs(old_string-string), -len(notes), -slot, -string)
                            if best is None or rank > best[0]:
                                best = rank, slot, string, delta
        if best is None:
            return choices
        _, slot, string, delta = best
        choices[slot] = string
        for key, diff in delta.items():
            counts[key] = counts[key] + diff


def repair_picking(project, audit):
    guitar = project['arrangements']['guitar']
    if guitar['configuration'].get('song_grips_version') != 1:
        return
    sections = guitar['section_patterns']['sections']
    by_section = {s['id']: s for s in sections}
    voice = project['accepted_vocal_project']
    bars = measure_timeline(voice)
    evidence = source_candidates(project)
    windows = assess(project)['windows']
    if not any(w['missing_pitch_classes'] for w in windows):
        return
    by_id = {n['id']: n for n in guitar['notes']}
    rows = {}
    for w in windows:
        a, b = w['start_tick'], w['end_tick']
        played = [by_id[i]['pitch_midi'] % 12 for i in w['actual_note_ids']
                  if min(b,by_id[i]['end_tick'])-max(a,by_id[i]['start_tick']) >= min(120,b-a)]
        rows[w['chord_id']] = dict(played=played, required=set(w['required_pitch_classes']),
                                  supported=set(evidence[w['chord_id']]['common_pitch_classes']))
    reviewed = [(r['start_tick'], r['end_tick']) for r in guitar.get('song_chord_changes', [])
                if r['basis'] == 'player_requested']
    locked = locked_note_ids(guitar)
    at_tick = defaultdict(set)
    for n in guitar['notes']:
        at_tick[n['start_tick']].add(n['string'])
    groups = defaultdict(lambda: defaultdict(list))
    for chart in guitar['fingering_diagrams']:
        if not chart.get('stable_vocal_shape_key'):
            continue
        for n in guitar['notes']:
            tick = n['start_tick']
            if not chart['start_tick'] <= tick < chart['end_tick'] or not n.get('stable_vocal_pattern_id'):
                continue
            if n['role'] == 'bass' or n.get('section_paired_pluck') or n['chord_id'] not in rows:
                continue
            section = by_section[n['stable_vocal_section_id']]
            slot = (tick-bars[n['texture_measure']-1]['start_tick'])//section['step_ticks']
            protected = (n['id'] in locked or any(n.get(k) for k in (*PROTECTED,'manual_locked','user_locked','locked_fields'))
                         or any(a <= tick < b for a,b in reviewed))
            key = (section['id'], chart['shape_name'])
            groups[key][slot].append((n, chart, protected))

    for (section_id, name), slots in groups.items():
        first = next(iter(slots.values()))[0][1]
        pitches = {int(s): (TUNING[int(s)]+first['capo']+f)%12 for s,f in first['frets'].items() if int(s) <= 5}
        usable = {}
        keys = set()
        for slot, entries in slots.items():
            if any(locked or n['string'] not in pitches or c['frets'] != first['frets'] or c['capo'] != first['capo']
                   or n['string'] != entries[0][0]['string'] for n,c,locked in entries):
                continue
            usable[slot] = [(n['chord_id'], n['string'], at_tick[n['start_tick']]-{n['string']}) for n,_,_ in entries]
            keys.update(n['chord_id'] for n,_,_ in entries)
        if not any(rows[k]['required']-set(rows[k]['played']) for k in keys):
            continue
        choices = _choose_slots({k: rows[k] for k in keys}, usable, pitches)
        if not choices:
            continue
        originals = []
        for slot,string in choices.items():
            for note,chart,_ in slots[slot]:
                originals.append((note, note.copy()))
                fret = chart['frets'][str(string)]
                note.update(string=string, fret=fret, pitch_midi=TUNING[string]+chart['capo']+fret,
                            finger=chart['fingers'].get(str(string), chart['fingers'].get(string,0)),
                            right_hand_token=str(string))
        path = grip_position_path(guitar, voice)
        if not path['valid']:
            for note,old in originals:
                note.update(old)
            continue
        for note,old in originals:
            # A chord can span two sections. Later choices must see the actual pitches.
            played = rows[note['chord_id']]['played']
            played.remove(old['pitch_midi']%12)
            played.append(note['pitch_midi']%12)
        section = by_section[section_id]
        section.setdefault('chord_slot_strings', {})[name] = {str(k): v for k,v in sorted(choices.items())}
        guitar['hand_positions'] = path['positions']
        guitar['grip_hand_positions'] = deepcopy(path['positions'])
        guitar['grip_position_rate'] = path.get('max_frets_per_second', 0.)
        audit['hand_path'] = {k: v for k,v in path.items() if k != 'positions'}
    if any(s.get('chord_slot_strings') for s in sections):
        guitar['notes'].sort(key=lambda n:(n['start_tick'],n['string'],n['id']))
        guitar['complete_grip_motion'] = derive(guitar)
        for group in (audit['sections'], guitar['readable_reuse']['rhythm_plans']):
            for s in group:
                changes = by_section[s['id']].get('chord_slot_strings')
                if changes:
                    s['chord_slot_strings'] = deepcopy(changes)
