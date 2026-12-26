"""Right-hand v2.8. Arrange measured attacks on the existing performance clock."""
from bisect import bisect_right
from collections import Counter, defaultdict
from functools import lru_cache
from itertools import product
from math import ceil

from accompaniment_analysis import SongClock
from accompaniment_arrange import TUNING
from accompaniment_observations_v38 import US
from accompaniment_plan_v38 import KEY, allowed
from accompaniment_plan_v39 import _inside, onset_slot
from accompaniment_plan_v310 import GRID, grid_slot
from accompaniment_plan_v312 import local_guitar_picking, piano_clusters, piano_keys, piano_texture, rejected_foreground
from accompaniment_policy import locked, ordered_total
import default_guitar_song_plan_v24 as shapes
import default_guitar_song_plan_v26 as selection
import default_guitar_song_plan_v27 as picking
from default_guitar_song_plan_v25 import _capo_edges, hard_protection as protect_v25
from default_guitar_song_plan_v27 import (SOURCE, _sources, _sort_ref, include_transition, is_source_note,
                                        picking_validator, protected_plucks, soft_boundaries, source_ref)
from guitar_capo import capo_at
from guitar_performance_actions import TECHNIQUES
from guitar_rhythm_beams import beat_origin, beat_ticks
from guitar_strum_continuity import match, observe
from harmony_v2_guitar import _digest

POLICY_VERSION = 'v2.8'
PIANO_ORIGIN = 'piano_to_guitar'
PIANO_PATTERN = 'PIANO_TO_GUITAR'
RULES = dict(maximum_span=4, preferred_span=3, maximum_shift_frets_per_second=12,
             low_fret=5, maximum_piano_fret=4, high_fret=7)
ORDINARY_ORIGINS = ('source_picking', PIANO_ORIGIN)


def recognition_config_digest():
    return _digest([POLICY_VERSION, picking.recognition_config_digest(), RULES])


def window_source(project):
    return shapes.window_source(project, policy_version=POLICY_VERSION)


def is_piano_adaptation(row):
    return (row.get('arrangement_origin') == PIANO_ORIGIN or row.get('realization_kind') == PIANO_ORIGIN
            or row.get('pattern_id') == PIANO_PATTERN or 'piano_to_guitar_ref' in row)


def _gate(snapshot):
    return dict(timeline_v38=snapshot['plan']['gate'], terminal_start_us=snapshot['plan']['terminal_start_us'],
                quiet_us=snapshot['observations'].get('quiet_us', ()))


def hard_protection(project, ir=None, gate=None):
    if ir and gate:
        ir = dict(ir, lead_voice=[n for n in ir.get('lead_voice', ()) if not rejected_foreground(n, gate)])
    return protect_v25(project, ir, gate)


def _inside_ranges(t, ranges):
    return any(a <= t < z for a, z in ranges)


def _closed(timeline, a, z):
    return any(r['state'] in ('ambient_rest', 'ringout') and r['start_tick'] < z and a < r['end_tick']
               for r in timeline)


def _connected(left, right, timeline, *, sections=(), capo_edges=(), protection=()):
    a, z = left['ranges'][-1][1], right['ranges'][0][0]
    return (right['measure'] == left['measure'] + 1 and 0 <= z - a <= 480
            and left.get('meter') == right.get('meter')
            and not _closed(timeline, a - 1, z + 1)
            and not any(a - 1 < c <= z for c in capo_edges)
            and not any(lo < z + 1 and a - 1 < hi for lo, hi in protection)
            and not any(s['kind'] != 'vocal' and s['start_tick'] < z + 1 and a - 1 < s['end_tick'] for s in sections))


def _introduced_by_piano(row, routes, sections, timeline):
    t = row['ranges'][0][0]
    # The vocal boundary can be inside the first editable measure.
    entrance = next((s['start_tick'] for s in sections if s['kind'] == 'vocal'
                     and s['start_tick'] <= t < s['end_tick']), None)
    if entrance is None or not row['start_tick'] <= entrance <= t or t - entrance > 480:
        return False
    prior = next((s for s in sections if s['kind'] in ('intro', 'interlude') and s['end_tick'] == entrance), None)
    near = next((b for b in routes.values() if b['start_tick'] < entrance <= b['end_tick']), None)
    return bool(prior and near and piano_texture(near) and not _closed(timeline, entrance - 1, t + 1))


def _switch_cost(b, neighbor, details, routes, bass):
    a, z = b['measure'], neighbor['measure']
    here, there = details[a], details[z]
    sa = here.get('guitar_slots') or here.get('slots', ())
    sz = there.get('guitar_slots') or there.get('slots', ())
    counts = len(sa), len(sz)
    density = abs(counts[0] - counts[1]) / max(1, *counts)
    pinch = abs(here.get('ge2', 0) / max(1, counts[0]) - there.get('ge2', 0) / max(1, counts[1]))
    grid = (routes.get(a, {}).get('picking_grid', GRID) != routes.get(z, {}).get('picking_grid', GRID))
    low = match(bass.get(a) or here.get('slots', ()), bass.get(z) or there.get('slots', ()))
    return .28 * density + .22 * pinch + .16 * grid + .34 * (1 - low)


def _smooth_modes(rows, modes, details, routes, timeline, *, bass=None, boundaries=None):
    bass = bass or {}
    boundaries = boundaries or {}
    def linked(a, b):
        return _connected(rows[a], rows[b], timeline, **boundaries)

    resolved = modes[:]
    for i in range(1, len(rows) - 1):
        kind, reason = modes[i]
        neighbor = modes[i - 1][0]
        if kind == neighbor or neighbor != modes[i + 1][0]:
            continue
        if not (linked(i - 1, i) and linked(i, i + 1)):
            continue
        number = rows[i]['measure']
        local, route = details[number], routes.get(number, {})
        if local.get('cadence') or route.get('confirmed_strum') or piano_texture(route):
            continue
        profiles = ([], [])
        for j in range(max(0, i - 2), min(len(rows), i + 3)):
            slots = details[rows[j]['measure']].get('guitar_slots')
            if (j != i and slots and modes[j][0] == neighbor
                    and all(linked(k, k + 1) for k in range(min(i, j), max(i, j)))):
                profiles[j > i].append(slots)
        rhythm = min(max((match(local.get('guitar_slots', ()), p) for p in side), default=0.) for side in profiles)
        same_groove = any(match(a, b) >= .60 for a in profiles[0] for b in profiles[1])
        local_chords = local.get('ge2', 0) >= 1 and local.get('chord_match', 0) >= .60
        backing = route.get('guitar_backing', {})
        if neighbor == 'transcribed_strum' and local_chords and rhythm >= .50 and same_groove:
            resolved[i] = ('transcribed_strum', 'continuous_chord_pulse')
        elif neighbor == 'template' and kind == 'source_picking':
            left, right = rows[i - 1], rows[i + 1]
            transition = (_switch_cost(rows[i], left, details, routes, bass)
                          + _switch_cost(rows[i], right, details, routes, bass)) / 2
            context = _switch_cost(left, right, details, routes, bass)
            independent = ((backing.get('non_pad_coverage') or 0) >= .82 and backing.get('beat_span', 0) >= .75
                           and backing.get('cluster_count', 0) >= 6)
            if not independent and (same_groove or context <= .34 or transition >= context + .12):
                resolved[i] = ('template', 'continuous_template')
    return resolved


def select_modes(assignments, shared, details, keys, *, capo_edges=(), protection=()):
    """Choose one texture per editable measure, based on local attacks and phrase context."""
    rows = sorted(assignments, key=lambda b: b['start_tick'])
    routes = {r['measure']: r for r in shared['bars']}
    timeline = shared['gate']
    starts = [r['start_tick'] for r in shared['bars']]
    piano_by_measure = defaultdict(list)
    for key in keys:
        i = bisect_right(starts, key['tick']) - 1
        if i >= 0:
            piano_by_measure[shared['bars'][i]['measure']].append(key)

    modes, grades = [], []
    for row in rows:
        number = row['measure']
        route, detail = routes.get(number, {}), details[number]
        local_sweeps = (shapes.admission(detail, False, 0) or row.get('nominal_strum')
                        and detail.get('ge2', 0) >= 2 and detail.get('chord_match', 0) >= .65
                        and detail.get('guitar_share', 0) >= .45)
        inherited = row['realization_kind'] == 'transcribed_strum' and (local_sweeps or not piano_texture(route))
        if route.get('confirmed_strum') or inherited:
            choice = ('transcribed_strum', row.get('continuity_reason') or 'verified_sweeps')
        elif local_guitar_picking(route, detail):
            choice = ('source_picking', 'independent_guitar_attacks')
        else:
            choice = ('template', None)
        modes.append(choice)
        n, d = map(int, row['meter'].split('/'))
        editable_ticks = sum(z - a for a, z in row['ranges'])
        minimum = max(1, ceil(3 * min(1., editable_ticks / (n * 1920 / d))))
        count = sum(1 for _ in piano_clusters(k for k in piano_by_measure[number]
                                            if _inside_ranges(k['tick'], row['ranges'])))
        grades.append(0 if detail.get('strong_drums') or detail.get('cadence') else
                      2 if piano_texture(route) and count >= minimum else
                      1 if piano_texture(route, weak=True) and count >= max(1, minimum - 1) else 0)

    sections = shared.get('effective_sections', ())
    boundaries = dict(sections=sections, capo_edges=capo_edges, protection=protection)
    bass = defaultdict(set)
    for n in shared.get('guitar_onsets', ()):
        if n['pitch'] <= 52 and n['measure'] in routes:
            bass[n['measure']].add(round((n['start_tick'] - routes[n['measure']]['start_tick']) / GRID) * GRID)
    modes = _smooth_modes(rows, modes, details, routes, timeline, bass=bass, boundaries=boundaries)
    active, weak_used = False, False
    for i, row in enumerate(rows):
        if i and not _connected(rows[i - 1], row, timeline, **boundaries):
            active, weak_used = False, False
        grade = grades[i]
        if modes[i][0] != 'template' or not grade:
            active, weak_used = False, False
            continue
        continuation = (i + 1 < len(rows) and grades[i + 1] == 2 and modes[i + 1][0] == 'template'
                        and _connected(row, rows[i + 1], timeline, **boundaries))
        inheritance = _introduced_by_piano(row, routes, shared.get('effective_sections', ()), timeline)
        if grade == 2 and (active or continuation or inheritance):
            modes[i] = (PIANO_ORIGIN, 'piano_handoff' if inheritance and not active else 'piano_phrase')
            active = True
        elif grade == 1 and active and not weak_used:
            modes[i] = (PIANO_ORIGIN, 'piano_phrase_continuation')
            weak_used = True
        else:
            active, weak_used = False, False
    return {row['measure']: decision for row, decision in zip(rows, modes)}


def plan_song(project, bars, library, digest, vocal_strum_evidence, *, strum_evidence, split_windows=None):
    from default_guitar_patterns import for_meter

    def split_for_strums():
        return split_windows(strum_reference=True)

    plan = selection.plan_song(project, bars, library, digest, vocal_strum_evidence, strum_evidence=strum_evidence,
                               **({'split_windows': split_for_strums} if split_windows is not None else {}))
    if split_windows is not None:
        # Leave the transcription windows selected by the acoustic strum
        # planner in place. Open partial safe windows for the other textures.
        prior = {b['measure']: b for b in plan['bar_assignments']}
        sweeps = {n for n, b in prior.items() if b['realization_kind'] == 'transcribed_strum'}
        editable = split_windows(preserve=sweeps)
        for b in editable:
            if b['measure'] in sweeps:
                continue
            n = min(prior, key=lambda number: abs(number - b['measure']), default=None)
            if n is None:
                use = next(p.id for p in library.values() if p.meter == b['meter'] and not p.strum
                           and p.suitable(plan['bpm'], True))
                b.update(pattern_id=use, main_pattern=use, dynamic='mp', local_grip_fallback=False,
                         realization_kind='template', section=1)
                continue
            reference = dict(prior[n])
            if b['measure'] not in prior:
                pattern = reference.get('reference_pattern_id', reference['pattern_id'])
                reference.update(realization_kind='template', pattern_id=for_meter(library[pattern], b['meter'],
                                                                                  plan['bpm'], library).id)
            reference.update(b)
            b.update(reference)
        plan['bar_assignments'] = editable
    snapshot = project[KEY]
    shared = snapshot['plan']
    assignments = plan['bar_assignments']
    details = observe(project, assignments, vocal_strum_evidence)
    clock = SongClock(project['accepted_vocal_project'])
    guitar = project['arrangements']['guitar']
    protection, _ = protected_plucks(project)
    decisions = select_modes(assignments, shared, details, piano_keys(snapshot, clock, _gate(snapshot)),
                             capo_edges=_capo_edges(guitar), protection=protection)
    source_grids = {b['measure']: b['picking_grid'] for b in shared['bars']}
    for row in assignments:
        number = row['measure']
        kind, reason = decisions[number]
        reference = row.get('reference_pattern_id', row['pattern_id'])
        if library[reference].strum:
            bpm = plan['bpm']
            arpeggio = next(p for p in library.values() if p.meter == row['meter'] and not p.strum
                            and p.suitable(bpm, True))
            reference = for_meter(arpeggio, row['meter'], bpm, library).id
        row.update(realization_kind=kind, pattern_id=reference if kind == 'template' else kind.upper(),
                   reference_pattern_id=reference, continuity_reason=reason,
                   picking_grid=source_grids[number] if kind == 'source_picking' else GRID)
    continuity = dict(plan['continuity_evidence'], v28=[
        dict(measure=number, kind=kind, reason=reason) for number, (kind, reason) in decisions.items()])
    plan.update(policy_version=POLICY_VERSION, recognition_config_digest=recognition_config_digest(),
                continuity_evidence=continuity, continuity_evidence_digest=_digest(continuity),
                music_omissions=[], piano_to_guitar_ranges=[])
    return plan



def _strong_attack(row):
    return (row.get('verified_attack') and len(set(row.get('views', ()))) >= 2
            and row.get('rise_db', 0) >= 3.0 and row.get('contrast_db', 0) >= 4.5
            and row.get('band_db', -120) > -80)


def _without_overtones(group, neighbors=(), exempt=()):
    """Filter weak octave/partial duplicates even when the legato graph is empty."""
    cap = group['capo']
    local = group['rows']
    kept = []
    for row in local:
        pitch = row['pitch']
        fret = shapes._lowest_fret(pitch, cap)
        weak = len(set(row.get('views', ()))) < 2 or row.get('contrast_db', 0) < 4.5
        level = row.get('band_db', row.get('level_db'))
        lower = [n for n in (*local, *neighbors)
                 if (step := pitch - n['pitch']) in (12, 19, 24)
                 and (low := n.get('band_db', n.get('level_db'))) is not None
                 and level is not None and (level < low or weak and level <= low + 2)
                 and (step == 12 and n in local or fret > RULES['high_fret'] and weak)]
        weaker_octave = any(pitch - n['pitch'] == 12 and level <= n.get('band_db', n.get('level_db')) - 8
                            for n in lower)
        if not (not _strong_attack(row) and row['id'] not in exempt and lower and (weak or weaker_octave)
                and (fret >= 6 or row.get('tone_role') == 'doubling')):
            kept.append(row)
    return kept


def _capable_links(groups, edges, limit):
    locations = {r['id']: (g, r) for g in groups for r in g['rows']}
    links = {}
    for pair, edge in edges.items():
        if pair[0] not in locations or pair[1] not in locations or edge['kind'] not in TECHNIQUES:
            continue
        (a, left), (b, right) = (locations[ref] for ref in pair)
        if not (a['tick'] < b['tick'] <= left['end_tick'] and a['capo'] == b['capo']):
            continue
        if any(picking.legato_kinds_for_edge(edge, left['pitch'] - base - a['capo'],
                                           right['pitch'] - base - b['capo'])
               for base in TUNING.values() if all(0 <= n['pitch'] - base - a['capo'] <= limit
                                                  for n in (left, right))):
            links[pair] = edge
    return links


@lru_cache(maxsize=1024)
def _finger_options(pitch, capo, limit, piano, high):
    options = []
    fold = shapes._lowest_fret(pitch, capo) > RULES['high_fret'] or high
    for string, base in TUNING.items():
        first = (pitch - capo - base) % 12
        if piano:
            options.extend((string, fret) for fret in range(first, min(limit, RULES['maximum_piano_fret']) + 1, 12))
        else:
            options.extend((string, fret) for octave in ((0, -12) if fold else (0,))
                           if 0 <= (fret := pitch + octave - capo - base) <= limit
                           and (fret <= RULES['high_fret'] or high))
    return options


def _loss(row):
    role = row.get('tone_role')
    if role in ('melody', 'anchor_bass', 'technique'):
        return 58
    if role in ('bass', 'contour', 'chord'):
        return 30 + 10 * bool(row.get('rhythmic_anchor'))
    if role == 'doubling' or shapes._lowest_fret(row['pitch'], row['capo']) > RULES['high_fret']:
        return 5 + 5 * _strong_attack(row)
    return 12 + 5 * min(3, len(set(row.get('views', ()))))


def _variants(group, rows, limit, span):
    from instrumental_fingerstyle_v2 import _positions

    capo = group['capo']
    chord = {int(k): f for k, f in group['chord'].get('frets', {}).items()}
    piano = group.get('realization_kind') == PIANO_ORIGIN
    options = []
    for r in rows:
        loss = _loss(dict(r, capo=capo))
        high = r.get('tone_role') in ('melody', 'technique') or _strong_attack(r) or r.get('high_phrase')
        voices = [(None, None, loss)]
        for s, f in _finger_options(r['pitch'], capo, limit, piano, high):
            p = TUNING[s] + f + capo
            penalty = (.22 * f + .9 * max(0, f - RULES['low_fret'])
                       + 1.4 * max(0, f - RULES['high_fret']) + .9 * (chord.get(s) != f))
            if piano:
                target = 46 + capo if r['tone_role'] in ('bass', 'anchor_bass') else 64 + capo
                penalty += .22 * abs(p - target) + .10 * abs(p - r['pitch'])
            else:
                penalty += 4 * (p != r['pitch']) if high else 2 * (p != r['pitch'])
            voices.append(((s, f), dict(r, pitch=p), penalty))
        options.append(voices)
    for variant in product(*options):
        occupied = [(s, r) for s, r, _ in variant if s is not None]
        grip = tuple(s for s, _ in occupied)
        pitches = [r['pitch'] for _, r in occupied]
        if len(set(pitches)) != len(pitches) or piano and pitches != sorted(pitches):
            continue
        pressed = [f for _, f in grip if f]
        if pressed and max(pressed) - min(pressed) > span:
            continue
        if _positions(tuple(sorted(grip)), max(1, limit)) and (not piano or len(grip) <= 3):
            yield (dict(group, rows=[r for _, r in occupied]), grip, ordered_total(c for _, _, c in variant))


def _fret_jump_ok(previous, current, elapsed, rate):
    # A transfer between fingers can use the three-fret span of a relaxed hand.
    if not previous or not current:
        return True
    reachable = rate * elapsed + RULES['preferred_span'] + 1.e-6
    return (all(min(abs(f - old) for old in previous) <= reachable for f in current)
            and all(min(abs(old - f) for f in current) <= reachable for old in previous))


def _strong_high_phrase(groups):
    last = None
    for group in groups:
        high = [r for r in group['rows'] if shapes._lowest_fret(r['pitch'], group['capo']) > RULES['high_fret']]
        if len(high) != 1:
            continue
        row = high[0]
        if last is not None:
            prior, tick = last
            if (0 < group['tick'] - tick <= 480 and 0 < abs(row['pitch'] - prior['pitch']) <= 7
                    and (_strong_attack(prior) or _strong_attack(row) or prior.get('high_phrase'))):
                prior['high_phrase'] = row['high_phrase'] = True
        last = row, group['tick']


def _performed_links(paths, links):
    held, matched = {}, set()
    for group, grip, _ in paths:
        for row, (string, fret) in zip(group['rows'], grip):
            left = held.get(string)
            if left:
                former, old_fret = left
                pair = former['id'], row['id']
                edge = links.get(pair)
                if (edge and former['end_tick'] >= group['tick']
                        and former['pitch'] == former['original_pitch'] and row['pitch'] == row['original_pitch']
                        and picking.legato_kinds_for_edge(edge, old_fret, fret)):
                    matched.update(pair)
            held[string] = row, fret
    return matched


def _best_path(groups, rows, clock, configuration, fixed, links, changes):
    from instrumental_fingerstyle_v2 import _positions

    limit = min(12, configuration.get('maximum_fret', 12))
    span = min(RULES['maximum_span'], configuration.get('maximum_hand_span', 4),
               configuration.get('maximum_fretted_span', 4))
    rate = movement_rate(configuration)
    by_tick = {g['tick']: g for g in groups}
    first, last = groups[0]['tick'], max(r['end_tick'] for g in groups for r in g['rows'])
    def seconds(t):
        return clock.seconds(t) if clock is not None else t / 960

    halo = 12 / rate if rate else float('inf')
    a, z = seconds(first)-halo, seconds(last)+halo
    nearby = [n for n in fixed if seconds(n['start_tick']) <= z and seconds(n['end_tick']) >= a]
    first_frame = min([first, *(n['start_tick'] for n in nearby)])
    last_frame = max([last, *(n['end_tick'] for n in nearby)])
    edges = {r['end_tick'] for g in groups for r in g['rows']} | {
        t for x in configuration.get('capo_segments', ()) if first_frame < (t := x['start_tick']) < last_frame}
    edges.update(t for t in changes if first_frame <= t < last_frame)
    fixed_starts, fixed_ends = defaultdict(list), defaultdict(list)
    for n in nearby:
        fixed_starts[n['start_tick']].append(n)
        fixed_ends[n['end_tick']].append(n['id'])
    roles = {r['id']: r.get('tone_role') for g in groups for r in g['rows']}
    # Last press does not reset on a release, an open string or a capo edge.
    states = [(0., None, (), (), None, False, None, None)]
    held_fixed = {}
    previous_time = None
    for tick in sorted(by_tick.keys() | edges | fixed_starts.keys() | fixed_ends.keys()):
        for ident in fixed_ends[tick]:
            held_fixed.pop(ident)
        held_fixed.update((n['id'], n) for n in fixed_starts[tick])
        group = by_tick.get(tick)
        capo = group['capo'] if group else capo_at(configuration, tick)
        fixed_frets = {n['string']: n['pitch_midi'] - TUNING[n['string']] - capo for n in held_fixed.values()}
        fixed_press = tuple(f + capo for s, f in fixed_frets.items() if f > 0
                            and any(n['string'] == s and n['start_tick'] == tick for n in held_fixed.values()))
        now = seconds(tick)
        distance = float('inf') if previous_time is None else rate * (now - previous_time) + 1.e-6
        variants = list(_variants(group, rows[tick], limit, span)) if group else [(None, (), 0)]
        choices = {}
        for cost, hand, held, last_press, press_time, ordinary_press, top, trace in states:
            before = {s: (f, stop, ref) for s, f, stop, ref in held}
            live = {s: r for s, r in before.items() if tick < r[1]}
            for played, grip, loss in variants:
                if any(s in fixed_frets for s, _ in grip) or fixed_frets.keys() & live.keys():
                    continue
                pressed_now = fixed_press + tuple(f + capo for _, f in grip if f)
                if pressed_now and press_time is not None and (grip or live or ordinary_press) and not _fret_jump_ok(
                        last_press, pressed_now, now - press_time, rate):
                    continue
                played_rows = played['rows'] if played else ()
                current = dict(live)
                current.update((s, (f + capo, r['end_tick'], r['id'])) for (s, f), r in zip(grip, played_rows))
                highs = [TUNING[s] + f for s, (f, _, ref) in current.items() if roles[ref] == 'contour']
                if highs:
                    lows = [TUNING[s] + f for s, (f, _, ref) in current.items() if roles[ref] in ('anchor_bass', 'bass')]
                    lows.extend(n['pitch_midi'] for n in held_fixed.values()
                                if n.get('arrangement_role') in ('anchor_bass', 'bass') or n.get('role') == 'bass')
                    if lows and min(highs) < max(lows):
                        continue
                frets = tuple(sorted((*fixed_frets.items(), *((s, f - capo) for s, (f, _, _) in current.items()))))
                positive = [f for _, f in frets if f > 0]
                width = max(positive, default=0) - min(positive, default=0)
                if current and (width > span or any(f < 0 or f > limit for _, f in frets)):
                    continue
                pos_options = _positions(frets, max(1, limit))
                if not pos_options and not current:
                    pos_options = (max(1, min(positive, default=1)),) if positive else range(1, limit + 1)
                if current and positive:
                    lower = max(1, max(positive) - span)
                    pos_options = (pos for pos in pos_options if pos >= lower)
                bonus = 0.
                new_top = top
                for (s, f), r in zip(grip, played_rows):
                    prior = before.get(s)
                    if (prior and prior[1] >= tick and r['pitch'] == r['original_pitch']
                            and (edge := links.get((prior[2], r['id']))) is not None):
                        if picking.legato_kinds_for_edge(edge, prior[0] - capo, f):
                            bonus += 13
                    if r.get('tone_role') == 'contour':
                        new_top = (r['original_pitch'], r['pitch'], tick)
                        if top and tick - top[2] <= 960:
                            delta = new_top[0] - top[0]
                            played_delta = new_top[1] - top[1]
                            loss += .35 * abs(delta - played_delta) + 4 * (delta * played_delta < 0)
                grasp = tuple((s, *current[s]) for s in sorted(current))
                press = tuple(sorted(set(pressed_now))) if pressed_now else last_press
                when = now if pressed_now else press_time
                scoped = bool(pressed_now and grip) if pressed_now else ordinary_press
                for pos in pos_options:
                    move = abs(pos + capo - hand) if hand is not None else 0
                    if move > distance and (current or held or (ordinary_press and fixed_press)):
                        continue
                    value = cost + loss - bonus + .7 * move + .018 * pos + 1.5 * max(0, width - 3)
                    key = (pos + capo, grasp, press, when, scoped, new_top)
                    if key not in choices or value < choices[key][0]:
                        step = (trace, played, grip, pos) if grip else trace
                        choices[key] = (value, pos + capo, grasp, press, when, scoped, new_top, step)
        states = sorted(choices.values(), key=lambda s: s[0])[:40]
        previous_time = now
    result = []
    trace = states[0][-1] if states else None
    while trace:
        trace, group, grip, pos = trace
        result.append((group, grip, pos))
    return result[::-1]


def solve_phrase_v28(groups, clock=None, configuration=None, *, legato_links=None, fixed=(), changes=()):
    if not groups:
        return []
    config = configuration or {}
    groups = [dict(g, rows=[dict(r) for r in g['rows']]) for g in sorted(groups, key=lambda g: g['tick'])]
    for g in groups:
        for r in g['rows']:
            r.setdefault('original_pitch', r['pitch'])
    _strong_high_phrase(groups)
    edges = {k: dict(kind=v) if isinstance(v, str) else v for k, v in (legato_links or {}).items()}
    links = _capable_links(groups, edges, min(12, config.get('maximum_fret', 12)))
    strong = {r['id'] for g in groups for r in g['rows'] if _strong_attack(r)}
    exempt = strong & {ref for pair in links for ref in pair}
    filtered, exceptions = {}, set()
    recent = []
    for g in groups:
        t = g['tick']
        recent = [r for r in recent if r['end_tick'] >= t
                  or clock is not None and clock.seconds(t) - clock.seconds(r['end_tick']) <= .06]
        if g.get('realization_kind') == PIANO_ORIGIN:
            filtered[t] = g['rows']
        else:
            clean = _without_overtones(g, recent)
            filtered[t] = [r for r in g['rows'] if r in clean or r['id'] in exempt]
            exceptions.update(r['id'] for r in filtered[t] if r not in clean)
        recent.extend(g['rows'])
    paths = _best_path(groups, filtered, clock, config, fixed, links, changes)
    while exceptions:
        rejected = exceptions - _performed_links(paths, links)
        if not rejected:
            break
        exceptions -= rejected
        filtered = {t: [r for r in rs if r['id'] not in rejected] for t, rs in filtered.items()}
        paths = _best_path(groups, filtered, clock, config, fixed, links, changes)
    for g, _, _ in paths:
        for r in g['rows']:
            if r['id'] in exceptions:
                r['requires_source_legato'] = True
    return paths



def _chord(project, bar, tick):
    measures = project['harmony_v2']['measures']
    if not 1 <= bar['measure'] <= len(measures):
        return {}
    offset = tick - bar['start_tick']
    return next((e for e in measures[bar['measure'] - 1]['events'] if e['at'] <= offset < e['end_at']), {})


def _beat_at(bar, tick):
    meter = bar.get('meter', (4, 4))
    unit = beat_ticks(meter)
    origin = beat_origin(bar['start_tick'], bar['end_tick'], unit, bar.get('pickup'))
    return (tick - origin) % unit == 0


def _piano_strikes(guitar, shared, clock, gate, ranges, keys, *, protection=()):
    from accompaniment_plan_v39 import _inside

    bars = {b['measure']: b for b in shared['bars']}
    edges = _capo_edges(guitar)
    clusters = {}
    sections = shared.get('effective_sections', ())
    cuts = sorted(edges | {t for a, z in protection for t in (a, z)}
                  | {s[k] for s in sections for k in ('start_tick', 'end_tick')})
    slices = []
    for number, a, z in ranges:
        points = [a, *(t for t in cuts if a < t < z), z]
        slices.extend((number, x, y) for x, y in zip(points, points[1:])
                      if not any(lo < y and x < hi for lo, hi in protection))
    prior_end = None
    prior_key = None
    phrase = 0
    for number, a, z in sorted(slices, key=lambda r: r[1]):
        bar = bars[number]
        scoped_key = (tuple(bar.get('meter', (4, 4))), capo_at(guitar, a), bisect_right(cuts, a))
        if scoped_key != prior_key or a - prior_end > 480 or _closed(gate['timeline_v38'], prior_end - 1, a + 1):
            phrase += 1
        prior_end, prior_key = z, scoped_key
        local_keys = [k for k in keys if a <= k['tick'] < z and a - 1.e-6 <= clock.tick(k['start_us'] / US) < z]
        for cluster in piano_clusters(local_keys):
            first = cluster[0]
            near = grid_slot(bar, clock.tick(first['start_us'] / US), GRID)
            tick = onset_slot(gate, clock, first['start_us'], near, bounds=(a, z), cuts=edges)
            if tick is None:
                continue
            # Each member must have sounded in this range. A chord can roll
            # over a 16th slot but it cannot cross a closed gate or capo change.
            window = _inside(gate['timeline_v38'], tick)
            stop = min(z, window['end_tick'], shared['terminal_start_tick'],
                       min((c for c in edges if tick < c), default=z))
            if stop - tick < 120:
                continue
            valid = [k for k in cluster if onset_slot(gate, clock, k['start_us'], tick, bounds=(tick, tick + 1),
                                                       cuts=edges) == tick]
            if valid:
                placed = clusters.setdefault(tick, (number, phrase, stop, []))
                placed[3].extend(valid)
    return clusters


def _piano_groups(project, clock, gate, ranges, keys, *, protection=()):
    if not ranges:
        return
    guitar = project['arrangements']['guitar']
    shared = project[KEY]['plan']
    bars = {b['measure']: b for b in shared['bars']}
    clusters = _piano_strikes(guitar, shared, clock, gate, ranges, keys, protection=protection)
    phase_votes = defaultdict(Counter)
    for tick, (number, phrase, _, _) in clusters.items():
        phase_votes[phrase][tick - bars[number]['start_tick']] += 1

    for tick, (number, phrase_id, stop, keys_at_tick) in sorted(clusters.items()):
        bar = bars[number]
        chord = _chord(project, bar, tick)
        previous = _chord(project, bar, tick - 1)
        changed = bool(chord and chord.get('chord_id') != previous.get('chord_id'))
        phase = tick - bar['start_tick']
        rhythmic = phase_votes[phrase_id][phase] >= 2
        strong = _beat_at(bar, tick) or changed
        by_pitch = {}
        for key in sorted(keys_at_tick, key=lambda k: (-len(set(k['views'])), -k['rise_db'], k['id'])):
            by_pitch.setdefault(key['pitch'], key)
        lows = min(by_pitch)
        highs = max(by_pitch)
        bass = lows if lows < 55 or len(by_pitch) > 1 and (strong or highs - lows >= 10) else None
        selection = {}
        if bass is not None:
            selection[bass] = 'anchor_bass' if strong else 'bass'
        if highs != bass:
            selection[highs] = 'contour'
        if strong and len(by_pitch) > 2 and len(selection) == 2:
            chord_pcs = {int(p) % 12 for p in chord.get('pitches', ())}
            chord_pcs.update((TUNING[int(s)] + f + capo_at(guitar, tick)) % 12
                             for s, f in chord.get('frets', {}).items() if f >= 0)
            inner = [p for p in by_pitch if p not in selection and p % 12 in chord_pcs
                     and all(p % 12 != q % 12 for q in selection)]
            if inner:
                p = max(inner, key=lambda x: (len(set(by_pitch[x]['views'])), by_pitch[x]['rise_db']))
                selection[p] = 'decoration'
        if not selection:
            selection[highs] = 'contour'
        rows = []
        for pitch, role in sorted(selection.items()):
            key = by_pitch[pitch]
            accent = strong or rhythmic and key['rise_db'] >= 5
            rows.append(dict(key, original_pitch=pitch, tone_role=role, rhythmic_anchor=rhythmic or strong,
                             measure=number, observation_ref=None, recovery_ref=None, verified_lead=False,
                             picking_grid=GRID, stop_tick=stop, start_tick=tick,
                             end_tick=min(stop, max(tick + GRID, key['end'])), source_accent=accent,
                             source_velocity=round(53 + min(19, max(0, key['rise_db'])) + 7 * accent)))
        yield dict(tick=tick, rows=rows, chord=chord, capo=capo_at(guitar, tick),
                   measure=number, picking_grid=GRID, realization_kind=PIANO_ORIGIN)


def _source_groups(project, spans, gate, clock, protection, lead_voice):
    guitar = project['arrangements']['guitar']
    shared = project[KEY]['plan']
    bars = {b['measure']: b for b in shared['bars']}
    admitted = {b['measure'] for b in bars.values() if local_guitar_picking(b)}
    rows = []
    for r in _sources(project[KEY], guitar, gate, clock, protection, (), lead_voice):
        t, number = r['start_tick'], r['measure']
        stop = next((z for a, z in spans if a <= t < z), None)
        if stop is None or number not in admitted:
            continue
        stop = min(stop, r['stop_tick'])
        if stop - t >= r['picking_grid']:
            rows.append(dict(r, stop_tick=stop, end_tick=min(stop, r['end_tick']), original_pitch=r['pitch']))

    local = {r['id']: r for r in rows}
    links = {(r['from_ref'], r['to_ref']): r for r in shared['legato_candidates'] if r['kind'] in TECHNIQUES
             and all(ref in local and local[ref]['measure'] == r['measure']
                     for ref in (r['from_ref'], r['to_ref']))}
    endpoints = {ref for pair in links for ref in pair}
    groups = []
    by_tick = defaultdict(list)
    for r in rows:
        by_tick[r['start_tick']].append(r)
    for tick, candidates in sorted(by_tick.items()):
        number = candidates[0]['measure']
        chord = _chord(project, bars[number], tick)
        cap = capo_at(guitar, tick)
        picked = {}
        for r in sorted(candidates, key=lambda r: (r['recovery_ref'] is not None, r['id'] not in endpoints,
                                                   -len(set(r['views'])), -r['rise_db'], _sort_ref(r['id']))):
            picked.setdefault(r['pitch'], r)
        low = min(picked)
        strong = _beat_at(bars[number], tick) or chord.get('chord_id') != _chord(
            project, bars[number], tick - 1).get('chord_id')
        chord_pcs = {(TUNING[int(s)] + f + cap) % 12 for s, f in chord.get('frets', {}).items() if f >= 0}
        for p, row in picked.items():
            if row['id'] in endpoints:
                role = 'technique'
            elif row.get('verified_attack') and any(n.get('verified_attack') and n['pitch_midi'] == p
                    and abs(n['start_seconds'] * US - row['start_us']) <= 42_000 for n in lead_voice):
                role = 'melody'
            elif p == low and (p < 57 or len(picked) > 1) and (strong or p < 52):
                role = 'anchor_bass' if strong else 'bass'
            elif p - 12 in picked and not _strong_attack(row):
                role = 'doubling'
            elif p % 12 in chord_pcs and (shapes._lowest_fret(p, cap) <= RULES['high_fret'] or _strong_attack(row)):
                role = 'chord'
            else:
                role = 'decoration'
            row.update(tone_role=role, rhythmic_anchor=strong)
        chosen = sorted(picked.values(), key=lambda r: (-_loss(dict(r, capo=cap)), _sort_ref(r['id'])))[:6]
        groups.append(dict(tick=tick, rows=sorted(chosen, key=lambda r: r['pitch']),
                           chord=chord, capo=cap, measure=number, picking_grid=candidates[0]['picking_grid'],
                           realization_kind='source_picking'))
    return groups, rows, links


def _write(paths, links):
    notes = picking._write_notes(paths, links)
    placements = {(g['tick'], s): (g, row) for g, shape, _ in paths for row, (s, _) in zip(g['rows'], shape)}
    for n in notes:
        group, row = placements[n['start_tick'], n['string']]
        kind = group['realization_kind']
        n.update(arrangement_origin=kind, arrangement_role=row['tone_role'],
                 source_pitch_midi=row['original_pitch'], source_octave_shift=n['pitch_midi'] - row['original_pitch'])
        if row.get('requires_source_legato'):
            n['requires_source_legato'] = True
        if kind == PIANO_ORIGIN:
            n.update(id=f"piano_to_guitar_{n['start_tick']}_{n['string']}", piano_to_guitar_ref=row['id'],
                     source_onset_us=row['start_us'], velocity=row['source_velocity'],
                     source_accent=row['source_accent'], role='bass' if row['tone_role'] in ('bass', 'anchor_bass') else 'harmony')
    return notes


def _actions(notes, other_ticks=()):
    ticks = {*other_ticks, *(n['start_tick'] for n in notes if n.get('articulation_origin') != 'left_hand_legato')}
    source = [n for n in notes if is_source_note(n)]
    adapted = [n for n in notes if is_piano_adaptation(n)]
    picks = picking._right_hand_actions(source, ticks)
    piano = picking._right_hand_actions(adapted, ticks, piano_adaptation=True)
    return sorted(picks + piano, key=lambda e: e['start_tick'])


def _play(project, plan, spans, *, gate=None, protection=(), lead_voice=(), fixed=(), piano=(), keys=()):
    from instrumental_arrangement_v2 import _merge

    if not spans and not piano:
        return [], []
    snapshot = project[KEY]
    guitar = project['arrangements']['guitar']
    clock = SongClock(project['accepted_vocal_project'])
    if gate is None:
        gate = _gate(snapshot)
        protection, _ = hard_protection(project)
    spans = _merge(spans)
    groups, rows, links = _source_groups(project, spans, gate, clock, protection, lead_voice)
    piano_groups = list(_piano_groups(project, clock, gate, piano, keys, protection=protection))
    groups.extend(piano_groups)
    editing = _merge([*spans, *((a, z) for _, a, z in piano)])
    retained = [n for n in fixed if not _inside_ranges(n['start_tick'], editing)]
    paths = solve_phrase_v28(groups, clock, guitar.get('configuration'), legato_links=links, fixed=retained,
                             changes=[r['tick'] for r in guitar.get('hand_positions', ())])
    notes = _write(paths, links)
    played = {source_ref(n) for n in notes}
    adapted = {n['piano_to_guitar_ref'] for n in notes if is_piano_adaptation(n)}
    misses = [dict(measure=r['measure'], start_tick=r['start_tick'], evidence_refs=[r['id']],
                   arrangement_origin='source_picking', reason='unplayable_or_redundant')
              for r in rows if r['id'] not in played]
    misses.extend(dict(measure=g['measure'], start_tick=g['tick'], evidence_refs=[r['id']],
                       arrangement_origin=PIANO_ORIGIN, reason='unplayable_or_redundant')
                  for g in piano_groups for r in g['rows'] if r['id'] not in adapted)
    plan['music_omissions'] = sorted([*(r for r in plan.get('music_omissions', ())
                                       if not _inside_ranges(r['start_tick'], editing)), *misses],
                                     key=lambda r: (r['start_tick'], r['arrangement_origin']))
    return _actions(notes, [n['start_tick'] for n in retained]), notes


def realize(project, plan, windows, record):
    from default_guitar_realization import realize_bar
    from default_guitar_patterns import load_patterns

    result = shapes.legacy.realize(project, plan, windows, record)
    library, _ = load_patterns()
    guitar = project['arrangements']['guitar']
    removed = {n['id'] for _, _, old in windows for n in old}
    fixed = [n for n in guitar['notes'] if n['id'] not in removed]
    spans, piano = [], []
    for b, segments, _ in windows:
        number, kind = b['measure'], b['realization_kind']
        if kind == 'source_picking':
            spans.extend(b['ranges'])
        elif kind == PIANO_ORIGIN:
            piano.extend((number, a, z) for a, z in b['ranges'])
        elif kind == 'template':
            result[number] = realize_bar(b, segments, library[b['pattern_id']])
            fixed.extend(result[number][1])
        else:
            fixed.extend(result[number][1])
    snapshot = project[KEY]
    gate = _gate(snapshot)
    keys = piano_keys(snapshot, SongClock(project['accepted_vocal_project']), gate) if piano else ()
    actions, notes = _play(project, plan, spans, gate=gate, protection=hard_protection(project)[0],
                           fixed=fixed, piano=piano, keys=keys)
    for b, _, _ in windows:
        if b['realization_kind'] not in ORDINARY_ORIGINS:
            continue
        local = [n for n in notes if n['picking_measure'] == b['measure']]
        if not local and b['realization_kind'] == PIANO_ORIGIN:
            b.update(realization_kind='template', pattern_id=b['reference_pattern_id'])
        else:
            b['confirmed_stop'] = not local
            result[b['measure']] = [e for e in actions if e['measure'] == b['measure']], local
    return result


def bridge(project, gate, ir):
    guitar = project['arrangements']['guitar']
    details = {r['measure']: r for r in guitar['default_right_hand_plan']['bar_assignments']}

    def admits(route, row):
        return (local_guitar_picking(route) and (row is None or row['realization_kind'] == 'source_picking')
                and not details.get(route['measure'], {}).get('confirmed_stop'))

    return selection.bridge(project, gate, ir, play=_play, refresh=refresh_picking_ranges,
                            admit=admits, protect=hard_protection)


def refresh_picking_ranges(guitar):
    from instrumental_arrangement_v2 import _merge

    picking.refresh_picking_ranges(guitar)
    plan = guitar['default_right_hand_plan']
    plan['piano_to_guitar_ranges'] = [list(pair) for pair in _merge(
        (n['start_tick'], n['end_tick']) for n in guitar['notes'] if is_piano_adaptation(n))]


def source_pitch_matches(note, original):
    played = note['pitch_midi']
    if 'source_pitch_midi' not in note and 'source_octave_shift' not in note:
        return played == original
    return (note.get('source_pitch_midi') == original and played - original == note.get('source_octave_shift')
            and note['source_octave_shift'] in (0, -12))


def rebuild_picking_actions(guitar):
    notes = [n for n in guitar['notes'] if is_ordinary_note(n)]
    ids = {n['id'] for n in notes}
    defaults = [e for e in guitar['default_pattern_actions'] if e.get('realization_kind') not in ORDINARY_ORIGINS]
    live = {n['id']: n for n in guitar['notes']}
    attacks = []
    for event in guitar['attack_events']:
        if event.get('realization_kind') in ORDINARY_ORIGINS:
            continue
        kept = [i for i in event['note_ids'] if i in live and i not in ids]
        if kept:
            row = event if kept == event['note_ids'] else dict(event, note_ids=kept,
                                                               kind='pinch' if len(kept) > 1 else 'pluck')
            if row is not event and 'strings' in row:
                row['strings'] = [live[i]['string'] for i in kept]
            attacks.append(row)
    for note in notes:
        for key in ('default_action_id', 'right_hand_token', 'right_hand_duration_source', 'right_hand_duration_ticks'):
            note.pop(key, None)
    actions = _actions(notes, picking._action_cuts(guitar, attacks))
    attacks.extend(dict(e, source=SOURCE, stroke=None, right_hand_duration_source=SOURCE,
                        right_hand_duration_ticks=e['action_span_ticks']) for e in actions)
    guitar['default_pattern_actions'] = sorted(defaults + actions, key=lambda e: e['start_tick'])
    guitar['attack_events'] = sorted(attacks, key=lambda e: e['start_tick'])
    refresh_picking_ranges(guitar)



def is_ordinary_note(note):
    return (is_source_note(note) or is_piano_adaptation(note)
            or note.get('arrangement_origin') == 'source_picking')


def apply_piano_gate(guitar, timeline, *, protected=()):
    removed = set()
    for n in guitar['notes']:
        if not is_piano_adaptation(n) or n['start_tick'] in protected:
            continue
        window = _inside(timeline, n['start_tick'])
        if not window or not allowed(timeline, n['start_tick'], n.get('verified_lead')):
            removed.add(n['id'])
            continue
        n['picking_stop_tick'] = min(n['picking_stop_tick'], window['end_tick'])
        n['end_tick'] = min(n['end_tick'], n['picking_stop_tick'])
    if removed:
        guitar['notes'] = [n for n in guitar['notes'] if n['id'] not in removed]


def movement_rate(config):
    return min(RULES['maximum_shift_frets_per_second'],
               config.get('maximum_position_change_frets_per_second', 12),
               config.get('maximum_shift_frets_per_second', 12))


def verify_comfort(guitar, clock):
    from guitar_finger_continuity import _frames, follow_fret_contacts
    from guitar_performance_actions import effective_techniques

    ordinary = {n['id'] for n in guitar['notes'] if is_ordinary_note(n)}
    if not ordinary:
        return
    config = guitar.get('configuration', {})
    span = min(RULES['maximum_span'], config.get('maximum_hand_span', 4), config.get('maximum_fretted_span', 4))
    rate = movement_rate(config)
    contacts = ()
    hand = (1, 20)
    last_time = None
    last_press = ()
    last_press_time = None
    previous_scope = last_press_scope = False
    slides = {t['to_note_id']: clock.seconds(t['start_tick']) for t in effective_techniques(guitar)
              if t['kind'] == 'slide'}
    for t, stop, notes, _, barres, _ in _frames(guitar, ordinary, physical=True, movement=(clock, ordinary, rate)):
        now = clock.seconds(t)
        cap = capo_at(guitar, t)
        scoped = any(n['id'] in ordinary for n in notes)
        frets = [n['fret'] for n in notes]
        pressed = [f for f in frets if f > 0] + [f for f, _, _ in barres.values()]
        if scoped and pressed and max(pressed) - min(pressed) > span:
            raise ValueError(f'协议 9 弦品跨度超过 {span} 品，拍位 {t}')
        if any(bool(n.get('finger')) != bool(n['fret']) for n in notes if scoped or n['start_tick'] < t):
            raise ValueError(f'协议 9 变调夹边界的实际按弦与指号不符，拍位 {t}')
        if last_time is not None:
            distance = rate * (now - last_time) + 1.e-6
            hand = hand[0] - distance, hand[1] + distance
        if pressed:
            lo, hi = max(pressed) + cap - span, min(pressed) + cap
            hand = max(hand[0], lo), min(hand[1], hi)
            if hand[0] > hand[1]:
                if scoped or previous_scope:
                    raise ValueError(f'协议 9 换把速度超过 {rate} 品每秒，拍位 {t}')
                hand = (min(lo, hi), max(lo, hi))
        moves = [n['fret'] + cap for n in notes if n['start_tick'] == t and n['fret'] > 0]
        if (moves and last_press_time is not None and (scoped or last_press_scope)
                and not _fret_jump_ok(last_press, moves, now - last_press_time, rate)):
            raise ValueError(f'协议 9 连续起音的实际品位跳跃过大，拍位 {t}')
        if moves:
            last_press, last_press_time, last_press_scope = moves, now, scoped
        contacts = follow_fret_contacts(contacts, notes, (n.get('finger', 0) for n in notes),
                                         t, now, cap, ordinary, rate, end_second=clock.seconds(stop),
                                         slide_starts=slides, barres=barres.items())
        if contacts is None:
            raise ValueError(f'协议 9 同一手指的移动速度超过 {rate} 品每秒，拍位 {t}')
        lows = [n['pitch_midi'] for n in notes if n.get('arrangement_role') in ('anchor_bass', 'bass') or n['role'] == 'bass']
        if lows and any(is_piano_adaptation(n) and n.get('arrangement_role') == 'contour'
                        and n['pitch_midi'] < max(lows) for n in notes if 'pitch_midi' in n):
            raise ValueError(f'协议 9 钢琴移植高声部低于持续主低音，拍位 {t}')
        last_time, previous_scope = now, scoped


def release_before_fret_shift(guitar, tick, clock, rate):
    from guitar_performance_actions import technique_endpoint_note_ids

    if rate <= 0:
        return False
    protected = technique_endpoint_note_ids(guitar)
    protected.update(i for n in guitar['notes'] if (link := n.get('pending_legato'))
                     for i in (n['id'], link['from_note_id']))
    released = int(clock.tick(clock.seconds(tick) - 1.5 / rate))
    candidates = [n for n in guitar['notes'] if is_ordinary_note(n) and n['id'] not in protected
                  and n.get('arrangement_role') not in ('anchor_bass', 'melody')
                  and n['fret'] > 0 and not locked(guitar, n) and n['start_tick'] + 30 <= released
                  < n['end_tick'] <= tick + 1]
    if not candidates:
        return False
    note = max(candidates, key=lambda n: (n['end_tick'], n['start_tick'], n['fret']))
    note['end_tick'] = released
    note['release_before_fret_shift'] = tick
    return True


def omit_unplayable(guitar, tick, clock=None):
    from guitar_performance_actions import technique_endpoint_note_ids

    plan = guitar['default_right_hand_plan']
    candidates = [n for n in guitar['notes'] if n['start_tick'] <= tick < n['end_tick']
                  and is_ordinary_note(n) and not locked(guitar, n)]
    if not candidates and clock is not None:
        rate = movement_rate(guitar.get('configuration', {}))
        candidates = [n for n in guitar['notes'] if n['end_tick'] <= tick
                      and rate * (clock.seconds(tick) - clock.seconds(n['end_tick'])) < 4
                      and is_ordinary_note(n) and not locked(guitar, n)]
    if not candidates:
        return False
    protected = technique_endpoint_note_ids(guitar)
    roles = ('decoration', 'doubling', 'chord', 'contour', 'bass', 'technique', 'anchor_bass', 'melody')
    note = min(candidates, key=lambda n: (n['id'] in protected, roles.index(n.get('arrangement_role', 'decoration')),
                                          -n['end_tick'], -n['fret']))
    discarded = {note['id']}
    notes = {n['id']: n for n in guitar['notes']}
    pairs = guitar.get('instrumental_techniques', ())
    while True:
        retired = [e for e in pairs if {e['from_note_id'], e['to_note_id']} & discarded]
        remaining = [e for e in pairs if e not in retired]
        bound = {e[k] for e in remaining if e.get('source_legato_ref') for k in ('from_note_id', 'to_note_id')}
        broken = {e[k] for e in retired for k in ('from_note_id', 'to_note_id')}
        broken.update(i for i, n in notes.items() if n.get('pending_legato', {}).get('from_note_id') in discarded)
        orphaned = {i for i in broken - discarded - bound if notes.get(i, {}).get('requires_source_legato')}
        if not orphaned:
            break
        discarded.update(orphaned)

    guitar['instrumental_techniques'] = remaining
    targets = {e['to_note_id'] for e in remaining}
    guitar['notes'] = [n for n in notes.values() if n['id'] not in discarded]
    for n in guitar['notes']:
        if n['id'] in broken:
            n.pop('pending_legato', None)
            if n['id'] not in targets:
                for key in ('articulation_origin', 'articulation_ref'):
                    n.pop(key, None)
    dead = [n for n in notes.values() if n['id'] in discarded]
    if 'finger_barres' in guitar:
        guitar['finger_barres'] = [b for b in guitar['finger_barres'] if not b.get('derived') or not any(
            n['start_tick'] < b['end_tick'] and b['start_tick'] < n['end_tick'] for n in dead)]
    for n in dead:
        plan.get('supplemental_fingers', {}).pop(n['id'], None)
        plan['music_omissions'].append(dict(measure=n['picking_measure'], start_tick=n['start_tick'],
                                          evidence_refs=[n.get('piano_to_guitar_ref') or source_ref(n) or n['id']],
                                          arrangement_origin=n['arrangement_origin'], reason='finger_continuity'))
    rebuild_picking_actions(guitar)
    return True


def verify_picking(guitar, snapshot, gate, clock, **options):
    from guitar_performance_actions import effective_techniques

    picking.verify_picking(guitar, snapshot, gate, clock, **options)
    endpoints = {t[k] for t in effective_techniques(guitar) if t.get('source_legato_ref')
                 for k in ('from_note_id', 'to_note_id')}
    if any(n.get('requires_source_legato') and n['id'] not in endpoints for n in guitar['notes']):
        raise ValueError('协议 9 泛音豁免缺少已生效的左手技巧')
    grids = {b['measure']: b['picking_grid'] for b in snapshot['plan']['bars']}
    for bar in guitar['default_right_hand_plan']['bar_assignments']:
        kind = bar['realization_kind']
        expected_grid = grids.get(bar['measure']) if kind == 'source_picking' else GRID
        if kind in ORDINARY_ORIGINS and (expected_grid is None or bar.get('picking_grid') != expected_grid):
            raise ValueError('协议 9 小节拨弦网格与原始起音或钢琴触键不符')
    notes = {n['id']: n for n in guitar['notes'] if is_piano_adaptation(n)}
    if notes:
        assignments = {b['measure']: b for b in guitar['default_right_hand_plan']['bar_assignments']
                       if b['realization_kind'] == PIANO_ORIGIN}
        original_gate = _gate(snapshot)
        keys = piano_keys(snapshot, clock, original_gate)
        spans = [(n, a, z) for n, b in assignments.items() for a, z in b['ranges']]
        strikes = _piano_strikes(guitar, snapshot['plan'], clock, original_gate, spans, keys,
                                 protection=options.get('protection', ()))
        by_ref = {k['id']: (tick, stop, k) for tick, (_, _, stop, cluster) in strikes.items() for k in cluster}
        seen = set()
        for n in notes.values():
            recognized, stop, key = by_ref.get(n.get('piano_to_guitar_ref'), (None, None, None))
            bar = assignments.get(n.get('picking_measure'))
            t, z = n['start_tick'], n['end_tick']
            cap = capo_at(guitar, t)
            window = _inside(gate['timeline_v38'], t)
            realized_stop = n.get('picking_stop_tick')
            if (key is None or key['id'] in seen or bar is None
                    or not any(a <= t < z <= b for a, b in bar['ranges'])
                    or (n.get('source_pitch_midi'), n.get('source_onset_us')) != (key['pitch'], key['start_us'])
                    or t != recognized or n.get('picking_grid') != GRID
                    or not window or not allowed(gate['timeline_v38'], t)
                    or type(realized_stop) is not int or not z <= realized_stop <= min(stop, window['end_tick'])
                    or z > max(t + GRID, key['end'])
                    or n.get('source_octave_shift') != n['pitch_midi'] - key['pitch']
                    or (n['pitch_midi'] - key['pitch']) % 12
                    or not 0 <= n['fret'] <= RULES['maximum_piano_fret']
                    or n['pitch_midi'] != TUNING[n['string']] + n['fret'] + cap):
                raise ValueError('协议 9 钢琴移植音的观测、可编辑范围或弦品不符')
            seen.add(key['id'])
        own = [e for e in guitar['default_pattern_actions'] if is_piano_adaptation(e)]
        others = picking._action_cuts(guitar, (e for e in guitar['attack_events'] if not is_piano_adaptation(e)))
        expected = picking._right_hand_actions([dict(n) for n in notes.values()], others, piano_adaptation=True)
        attacks = [e for e in guitar['attack_events'] if is_piano_adaptation(e)]
        if (own != expected or len(attacks) != len(expected)
                or any(a.get('right_hand_duration_ticks') != e['action_span_ticks']
                       or any(a.get(k) != v for k, v in e.items()) for a, e in zip(attacks, expected))
                or any(notes[i].get('default_action_id') != e['id']
                       or notes[i].get('right_hand_duration_ticks') != e['action_span_ticks']
                       for e in expected for i in e['note_ids'])):
            raise ValueError('协议 9 钢琴移植动作与拨弦音符不符')
    verify_comfort(guitar, clock)
