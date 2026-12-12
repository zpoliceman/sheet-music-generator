"""按起音和收音分段求左手指法。每个音在 [start_tick, end_tick) 内只分配一次。"""
from bisect import bisect_right
from collections import defaultdict
from itertools import product
from operator import itemgetter

from approved_guitar_grips import approved, chord_key
from guitar_complete_grip_motion import locked_note_ids
from guitar_performance_actions import effective_techniques

FINGERS = (1, 2, 3, 4)
VERSION = 1


def _targets(notes, scopes):
    if scopes is None:
        return {n['id'] for n in notes}
    if isinstance(scopes, (str, dict)):
        scopes = [scopes]
    elif isinstance(scopes, tuple) and len(scopes) == 2 and isinstance(scopes[0], int):
        scopes = [scopes]
    names, ranges = set(), []
    for scope in scopes:
        if isinstance(scope, str):
            names.add(scope)
        elif isinstance(scope, dict):
            ranges.append((scope['start_tick'], scope['end_tick']))
        else:
            ranges.append(tuple(scope))
    return {n['id'] for n in notes if n['id'] in names or n.get('section') in names
            or any(a <= n['start_tick'] < z for a, z in ranges)}


def _hints(guitar):
    library = approved() or {}
    for chart in guitar.get('fingering_diagrams', ()):
        frets = {int(s): f for s, f in chart.get('frets', {}).items()}
        name = chart.get('shape_name') or chart.get('name')
        row = None
        if name and name != 'N.C.':
            row = library.get(chord_key(name), {}).get(tuple(frets.get(s, -1) for s in range(6, 0, -1)))
        fingers = row['建议手指_按弦号'] if row else chart.get('fingers', {})
        barre = row['横按'] if row else chart.get('barre')
        yield dict(chart, frets=frets, fingers={int(s): int(f) for s, f in fingers.items()}, barre=barre)


def _frames(guitar, targets):
    """状态边界也包括收音和横按变化。区间外的保持音仍占用弦和手指。"""
    starts = defaultdict(list)
    ends = defaultdict(list)
    changes = defaultdict(list)
    supplemental = (guitar.get('default_right_hand_plan') or {}).get('supplemental_fingers', {})
    for n in guitar['notes']:
        if n['id'] in supplemental:
            n = dict(n, finger=supplemental[n['id']])
        if n['end_tick'] <= n['start_tick'] or not 1 <= n['string'] <= 6 or n['fret'] < 0:
            raise ValueError(f'弦品或发声区间无效 {n["id"]}')
        starts[n['start_tick']].append(n)
        ends[n['end_tick']].append(n['id'])
    for row in guitar.get('hand_positions', ()):
        changes[row['tick']].append(('position', row, True))
    for table, rows in (('chart', _hints(guitar)), ('barre', guitar.get('finger_barres', ()))):
        for row in rows:
            if row['end_tick'] <= row['start_tick']:
                raise ValueError(f'按弦区间无效 {row["start_tick"]}')
            changes[row['start_tick']].append((table, row, True))
            changes[row['end_tick']].append((table, row, False))
    ticks = sorted(starts.keys() | ends.keys() | changes.keys())
    active, guides = {}, {'chart': [], 'barre': []}
    position = None
    for tick, end in zip(ticks, ticks[1:]):
        for key in ends[tick]:
            del active[key]
        for n in starts[tick]:
            active[n['id']] = n
        for table, row, on in changes[tick]:
            if table == 'position':
                position = row['position']
            elif on:
                guides[table].append(row)
            else:
                guides[table].remove(row)
        if not any(i in targets for i in active):
            continue
        notes = sorted(active.values(), key=itemgetter('string', 'id'))
        if len({n['string'] for n in notes}) != len(notes):
            raise ValueError(f'同弦重复发声 {tick}')
        hints, bars = {}, {}
        for chart in guides['chart']:
            for n in notes:
                s = n['string']
                if chart['frets'].get(s) == n['fret'] and s in chart['fingers']:
                    hints[n['id']] = chart['fingers'][s]
            # A reviewed voicing can depart from the suggested diagram. The actual
            # strings then determine the grip. An explicitly stored barre still binds.
            if chart.get('barre') and all(chart['frets'].get(n['string'], n['fret']) == n['fret']
                                          for n in notes):
                a, b, fret = chart['barre']
                finger = chart['fingers'].get(a, chart['fingers'].get(b, 1))
                bars[finger] = (fret, min(a, b), max(a, b))
        explicit = {}
        for row in guides['barre']:
            finger = row['finger']
            shape = (row['fret'], row['low_string'], row['high_string'])
            if finger in explicit and explicit[finger] != shape:
                raise ValueError(f'同一手指有两处横按 {tick}')
            explicit[finger] = shape
        bars.update(explicit)
        yield tick, end, notes, hints, bars, position or _position(notes)


def _occupancy(notes, digits, barres, infer=False):
    fingers = dict(barres)
    for n, finger in zip(notes, digits):
        s, f = n['string'], n['fret']
        if f == 0 and finger == 0:
            continue
        if not f or type(finger) is not int or finger not in FINGERS:
            return None
        old = fingers.get(finger)
        if old is None:
            fingers[finger] = (s, f)
        elif len(old) == 3 and old[0] == f and old[1] <= s <= old[2]:
            continue
        elif infer and finger not in barres and (old[1] if len(old) == 2 else old[0]) == f:
            first = old[0] if len(old) == 2 else old[1]
            fingers[finger] = (f, first, s)
        else:
            return None
    for finger, position in fingers.items():
        if len(position) == 3:
            f, a, b = position
            if finger not in FINGERS or not (f > 0 and 1 <= a < b <= 6):
                return None
            if any(a <= n['string'] <= b and n['fret'] < f for n in notes):
                return None
    return fingers


def _locked(guitar):
    protected = locked_note_ids(guitar) | set(guitar.get('locked_note_ids', ()))
    flags = ('locked', 'manual_locked', '_locked', 'lock_fingering', 'user_locked',
             'selection_action_id')
    return protected | {n['id'] for n in guitar['notes'] if any(n.get(k) for k in flags)
                        or 'finger' in (n.get('locked_fields') or ())}


def _position(notes):
    return next((n['hand_position'] for n in notes if n.get('hand_position')),
                max(1, max((n['fret'] for n in notes), default=0)-3))


def solve_continuous_fingerings(guitar, vocal_project, *, scopes=None):
    """动态规划保留每种在响指法的最低代价前驱，回溯并复验后才写入指号和横按。"""
    targets = _targets(guitar['notes'], scopes)
    editable = targets - _locked(guitar)
    required = {}
    for t in guitar.get('instrumental_techniques', ()):
        for side in ('from', 'to'):
            if side+'_finger' in t:
                key = t[side+'_note_id']
                finger = t[side+'_finger']
                if required.setdefault(key, finger) != finger:
                    raise ValueError(f'同一持续音有两个技巧指号 {key}')
    if not targets:
        return dict(valid=True, errors=[], changed=0, timeline=[], checked_notes=0)
    # Recompute derived barres in the solved range, retaining independent outside intervals.
    ranges = sorted((n['start_tick'], n['end_tick']) for n in guitar['notes'] if n['id'] in targets)
    outside = [b for b in guitar.get('finger_barres', ())
               if not b.get('derived') or not any(a < b['end_tick'] and z > b['start_tick'] for a, z in ranges)]
    view = dict(guitar, finger_barres=outside)
    paths = [(0, {}, {}, None)]
    explored = 0
    for tick, end, notes, hints, bars, position in _frames(view, targets):
        states = {}
        for cost, held, previous, parent in paths:
            choices = []
            for n in notes:
                key = n['id']
                if key not in editable:
                    choices.append((n.get('finger', 0),))
                elif key in held:
                    choices.append((held[key],))
                elif key in required:
                    choices.append((required[key],))
                else:
                    choices.append(FINGERS if n['fret'] else (0,))
            for digits in product(*choices):
                fingers = _occupancy(notes, digits, bars, infer=True)
                if fingers is None:
                    continue
                explored += 1
                score = cost
                for n, finger in zip(notes, digits):
                    if not finger or n['id'] in held:
                        continue
                    if n['id'] in hints and hints[n['id']] != finger:
                        score += 100
                    score += abs(finger - max(1, min(4, n['fret'] - position + 1)))
                    # Keep a legal existing fingering ahead of small ergonomic gains.
                    # An approved chord hint has the higher weight above.
                    if n.get('finger') == finger:
                        score -= 10
                    if previous.get(finger) == (n['string'], n['fret']):
                        score -= 2
                score += 3 * sum(len(v) == 3 and k not in bars for k, v in fingers.items())
                if digits in states and states[digits][0] <= score:
                    continue
                assigned = {n['id']: d for n, d in zip(notes, digits)}
                inferred = [dict(start_tick=tick, end_tick=end, finger=k, fret=v[0], derived=True,
                                 low_string=v[1], high_string=v[2])
                            for k, v in fingers.items() if len(v) == 3 and k not in bars]
                states[digits] = (score, assigned, fingers, (parent, assigned, inferred))
        if not states:
            raise ValueError(f'持续按弦、锁定指号或横按冲突，无法分配手指 {tick}')
        paths = list(states.values())
    cost, _, _, link = min(paths, key=itemgetter(0))
    assignment, barres = {}, []
    while link:
        link, digits, inferred = link
        assignment.update(digits)
        barres.extend(inferred)
    updates = {i: assignment[i] for i in editable}
    view['notes'] = [dict(n, finger=updates[n['id']]) if n['id'] in updates else n for n in guitar['notes']]
    view['finger_barres'] = sorted(outside + barres, key=itemgetter('start_tick', 'finger'))
    report = validate_finger_continuity(view, vocal_project, scopes=scopes)
    if not report['valid']:
        raise ValueError(str(report['errors'][:4]))
    changed = 0
    for n in guitar['notes']:
        if n['id'] in updates:
            changed += int(n.get('finger') != updates[n['id']])
            n['finger'] = updates[n['id']]
    if view['finger_barres'] or 'finger_barres' in guitar:
        guitar['finger_barres'] = view['finger_barres']
    return dict(report, changed=changed, cost=cost, explored=explored)


def _frets(state):
    return [v[1] if len(v) == 2 else v[0] for v in state['fingers'].values()]


def _covers(pos, string, fret):
    return pos == (string, fret) or (len(pos) == 3 and pos[0] == fret and pos[1] <= string <= pos[2])


def can_apply_technique(state_timeline, from_note, to_note, kind, *, clock, max_span=4):
    """用求解或校验报告的 timeline 检查一次转接。勾弦预按从前音开始预留。"""
    a, b = from_note, to_note
    s, f, g = a['string'], a['fret'], b['fret']
    i, j = a.get('finger', 0), b.get('finger', 0)
    start, target = a['start_tick'], b['start_tick']
    if (s != b['string'] or a['end_tick'] != target or not start < target < b['end_tick']
            or (clock is not None and not clock.seconds(start) < clock.seconds(target))):
        return False
    if any((d not in FINGERS if fret else d != 0) for fret, d in ((f, i), (g, j))):
        return False
    if kind == 'hammer_on':
        if not (f < g and i < j):
            return False
    elif kind == 'pull_off':
        if not (f > g and i > j):
            return False
    elif kind == 'slide':
        if not (f and g and f != g and i == j and abs(f-g) <= max_span):
            return False
    else:
        return False
    timeline = state_timeline
    index = bisect_right(timeline, start, key=itemgetter('start_tick')) - 1
    if index < 0:
        return False
    cursor = start
    while index < len(timeline):
        state = timeline[index]
        if not state['start_tick'] <= cursor < state['end_tick']:
            return False
        current = state['strings'].get(s)
        expected = b if cursor == target else a
        if not current or any(current[k] != expected.get(k, 0) for k in ('id', 'fret', 'finger')):
            return False
        fingers = state['fingers']
        pressed = [x for x in (f, g) if x] + _frets(state)
        if max(pressed) - min(pressed) > max_span:
            return False
        if cursor == target:
            if kind == 'slide' and len(fingers[i]) != 2:
                return False
            if kind == 'hammer_on' and i:
                # Reserve the lower finger until the hammered note is released.
                while index < len(timeline) and timeline[index]['start_tick'] < b['end_tick']:
                    frame = timeline[index]
                    pos = frame['fingers'].get(i)
                    if pos is not None and not _covers(pos, s, f):
                        return False
                    span = [f, *_frets(frame)]
                    if max(span) - min(span) > max_span:
                        return False
                    index += 1
            return True
        if kind == 'hammer_on' and j in fingers and state['end_tick'] == target:
            return False
        if kind == 'pull_off':
            if len(fingers[i]) == 3 or (j in fingers and not _covers(fingers[j], s, g)):
                return False
        if kind == 'slide':
            if len(fingers[i]) == 3:
                return False
            # A stationary finger must stay on the same side of the sliding
            # finger throughout its travel. A barre cannot move with it.
            for digit, pos in fingers.items():
                fret = pos[0] if len(pos) == 3 else pos[1]
                if digit < i and fret > min(f, g) or digit > i and fret < max(f, g):
                    return False
        for pos in fingers.values():
            if len(pos) == 3 and pos[1] <= s <= pos[2] and pos[0] > min(f, g):
                return False
        cursor = state['end_tick']
        index += 1
    return False


def validate_finger_continuity(guitar, vocal_project, *, techniques=None, scopes=None):
    """独立按半开区间复核。timeline 记录每指的弦品或横按，以及各弦发声起止。"""
    notes = {n['id']: n for n in guitar['notes']}
    targets = _targets(guitar['notes'], scopes)
    timeline, errors = [], []
    if len(notes) != len(guitar['notes']):
        errors.append('音符编号重复，无法跟踪持续指号')
    if techniques is None:
        techniques = guitar.get('instrumental_techniques', ())
    # A pair straddling the requested range still needs both endpoint states.
    checked = set(targets)
    for t in techniques:
        pair = {t.get('from_note_id'), t.get('to_note_id')}
        if pair & targets:
            checked.update(pair)
    try:
        for tick, end, active, _, bars, position in _frames(guitar, checked):
            digits = tuple(n.get('finger', 0) for n in active)
            fingers = _occupancy(active, digits, bars)
            if fingers is None:
                errors.append(f'同指占用、指号或横按冲突 {tick}')
                continue
            strings = {n['string']: dict(id=n['id'], fret=n['fret'], finger=d, start_tick=n['start_tick'],
                                         end_tick=n['end_tick']) for n, d in zip(active, digits)}
            timeline.append(dict(start_tick=tick, end_tick=end, position=position,
                                 fingers=fingers, strings=strings))
    except (KeyError, ValueError) as exc:
        errors.append(str(exc))
    if techniques and not errors:
        from accompaniment_analysis import SongClock
        clock = SongClock(vocal_project) if (vocal_project or {}).get('timing', {}).get('knots') else None
        pairs = effective_techniques(dict(guitar, instrumental_techniques=techniques))
        if len(pairs) != len(techniques):
            errors.append('技巧端点与音符不符')
        # Reserve a pre-pressed pull-off target or a hammer's held lower finger.
        # A later pair must respect reservations made by every earlier pair.
        for t in pairs:
            a, b = notes[t['from_note_id']], notes[t['to_note_id']]
            if a['id'] not in targets and b['id'] not in targets:
                continue
            if not can_apply_technique(timeline, a, b, t['kind'], clock=clock):
                errors.append(f'{t["kind"]} 指法或跨度不成立 {a["id"]} → {b["id"]}')
                continue
            if t['kind'] == 'slide':
                continue
            low, high = (a, b) if t['kind'] == 'hammer_on' else (b, a)
            if low['fret']:
                index = bisect_right(timeline, high['start_tick'], key=itemgetter('start_tick'))-1
                while index < len(timeline) and timeline[index]['start_tick'] < high['end_tick']:
                    timeline[index]['fingers'].setdefault(low['finger'], (low['string'], low['fret']))
                    index += 1
    return dict(valid=not errors, errors=errors, timeline=timeline, checked_notes=len(targets))
