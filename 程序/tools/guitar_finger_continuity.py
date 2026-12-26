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


def _frames(guitar, targets, *, physical=False, movement=None):
    """状态边界也包括收音和横按变化。区间外的保持音仍占用弦和手指。"""
    starts = defaultdict(list)
    ends = defaultdict(list)
    changes = defaultdict(list)
    if physical:
        from guitar_capo import capo_at

        capos = {s['start_tick'] for s in guitar.get('configuration', {}).get('capo_segments', ())}
        for tick in capos:
            changes[tick]
    if movement is not None:
        clock, movement_notes, rate = movement
        margin = 12 / rate if rate else float('inf')
        near = []
        for a, z in sorted((clock.seconds(n['start_tick']) - margin, clock.seconds(n['end_tick']) + margin)
                           for n in guitar['notes'] if n['id'] in movement_notes):
            if near and a <= near[-1][1]:
                near[-1][1] = max(near[-1][1], z)
            else:
                near.append([a, z])
        near_starts = [a for a, _ in near]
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
            if movement is None or not near:
                continue
            i = bisect_right(near_starts, clock.seconds(end)) - 1
            if i < 0 or clock.seconds(tick) > near[i][1]:
                continue
        notes = sorted(active.values(), key=itemgetter('string', 'id'))
        if physical and capos:
            capo = capo_at(guitar, tick)
            notes = [dict(n, fret=n['fret'] + capo_at(guitar, n['start_tick']) - capo) for n in notes]
            if any(n['fret'] < 0 for n in notes):
                raise FingerAssignmentError(tick)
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


def follow_fret_contacts(previous, notes, digits, tick, second, capo, targets, rate, *,
                         end_second=None, slide_starts=None, barres=()):
    """Record each finger's fret and the end of its actual occupation frame."""
    current = {digit: (fret, time, scoped) for digit, (fret, time, scoped) in previous
               if rate * (second - time) < 12}
    until = second if end_second is None else end_second
    for n, digit in zip(notes, digits):
        if not digit or end_second is None and n['start_tick'] != tick:
            continue
        fret = n['fret'] + capo
        scoped = n['id'] in targets
        old = current.get(digit)
        if old and (scoped or old[2]) and fret != old[0]:
            free = (slide_starts or {}).get(n['id'], old[1])
            if abs(fret - old[0]) > rate * max(0., second - free) + 1.e-6:
                return None
        current[digit] = (fret, until, scoped or bool(old and old[1] == until and old[2]))
    for digit, shape in barres:
        fret = shape[0] + capo
        if digit in current and current[digit][1] == until and current[digit][0] == fret:
            continue
        old = current.get(digit)
        scoped = bool(targets and any(n['id'] in targets for n in notes))
        if old and (scoped or old[2]) and abs(fret - old[0]) > rate * max(0., second-old[1]) + 1.e-6:
            return None
        current[digit] = (fret, until, scoped)
    return tuple(sorted(current.items()))


class FingerAssignmentError(ValueError):
    def __init__(self, tick):
        super().__init__(f'持续按弦、锁定指号或横按冲突，无法分配手指 {tick}')
        self.tick = tick


def solve_continuous_fingerings(guitar, vocal_project, *, scopes=None, legato=(), fret_rate=None, movement_notes=()):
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
    by_id = {n['id']: n for n in guitar['notes']} if legato else {}
    incoming = {t['to_note_id']: (by_id[t['from_note_id']], t['kind'], t.get('fallback_kind')) for t in legato
                if t['from_note_id'] in by_id}
    if fret_rate is not None:
        from accompaniment_analysis import SongClock
        from guitar_capo import capo_at

        clock = SongClock(vocal_project)
    paths = [(0, {}, {}, None, ())]
    explored = 0
    movement = (clock, movement_notes, fret_rate) if fret_rate is not None else None
    for tick, end, notes, hints, bars, position in _frames(view, targets, physical=movement is not None, movement=movement):
        states = {}
        if fret_rate is not None:
            second, released, capo = clock.seconds(tick), clock.seconds(end), capo_at(guitar, tick)
        for cost, held, previous, parent, contacts in paths:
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
                slides = {}
                if movement is not None:
                    for n, digit in zip(notes, digits):
                        edge = incoming.get(n['id'])
                        if edge and edge[1] == 'slide' and n['start_tick'] == tick:
                            left = edge[0]
                            old = held.get(left['id'])
                            if old is not None and _legato_transition(left, n, 'slide', old, digit, previous, fingers):
                                slides[n['id']] = clock.seconds(left['start_tick'])
                updated = (follow_fret_contacts(contacts, notes, digits, tick, second, capo, movement_notes, fret_rate,
                                                end_second=released, slide_starts=slides, barres=bars.items())
                           if movement is not None else ())
                if updated is None:
                    continue
                explored += 1
                score = cost
                for n, finger in zip(notes, digits):
                    if n['id'] in held:
                        continue
                    if n['id'] in incoming:
                        left, kind, fallback = incoming[n['id']]
                        digit = held.get(left['id'])
                        if digit is not None:
                            if _legato_transition(left, n, kind, digit, finger, previous, fingers):
                                score -= 120
                            elif fallback and _legato_transition(left, n, fallback, digit, finger, previous, fingers):
                                score -= 110
                    if not finger:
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
                key = (digits, updated) if fret_rate is not None else digits
                if key in states and states[key][0] <= score:
                    continue
                assigned = {n['id']: d for n, d in zip(notes, digits)}
                inferred = [dict(start_tick=tick, end_tick=end, finger=k, fret=v[0], derived=True,
                                 low_string=v[1], high_string=v[2])
                            for k, v in fingers.items() if len(v) == 3 and k not in bars]
                states[key] = (score, assigned, fingers, (parent, assigned, inferred), updated)
        if not states:
            raise FingerAssignmentError(tick)
        paths = (sorted(states.values(), key=itemgetter(0))[:96] if fret_rate is not None else list(states.values()))
    cost, _, _, link, _ = min(paths, key=itemgetter(0))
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


def _legato_transition(a, b, kind, first, second, previous, current):
    """Prefer compatible fingers at the transition. The full timeline checks the reservations."""
    f, g, string = a['fret'], b['fret'], a['string']
    if kind == 'hammer_on':
        return (first < second and second not in previous
                and (first not in current or _covers(current[first], string, f)))
    if kind == 'pull_off':
        return (first > second and len(previous[first]) == 2
                and (second not in previous or _covers(previous[second], string, g)))
    return (kind == 'slide' and first == second and f and g and len(previous[first]) == len(current[second]) == 2
            and all(not (digit < first and fret > min(f, g) or digit > first and fret < max(f, g))
                    for digit, pos in previous.items() if digit != first
                    for fret in (pos[1] if len(pos) == 2 else pos[0],)))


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
    from accompaniment_policy import uses_v312_plan

    physical = uses_v312_plan(guitar.get('default_right_hand_policy_version',
                                         guitar.get('default_right_hand_plan', {}).get('policy_version')))
    try:
        for tick, end, active, _, bars, position in _frames(guitar, checked, physical=physical):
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
