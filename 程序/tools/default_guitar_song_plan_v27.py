"""Protocol 8 picking, using the shared acoustic attacks and legato candidates."""
from bisect import bisect_right
from collections import Counter, defaultdict
from copy import deepcopy
from functools import cache, partial
from itertools import pairwise
from math import ceil, isfinite
from pathlib import Path
from types import FunctionType, SimpleNamespace
import sys

from accompaniment_analysis import SongClock
from accompaniment_arrange import TUNING
from accompaniment_observations_v311 import LEGACY_FEATURE_VERSION
from accompaniment_observations_v38 import US
from accompaniment_plan_v38 import KEY, allowed
from accompaniment_plan_v39 import _inside
from accompaniment_plan_v310 import FINE_GRID, onset_slot
from accompaniment_policy import locked
from default_guitar_song_plan_v23 import include_transition
import default_guitar_song_plan_v24 as shapes
import default_guitar_song_plan_v26 as previous
from default_guitar_song_plan_v25 import _capo_edges, _lead_match, hard_protection, protected_plucks, soft_boundaries
from guitar_capo import capo_at
from guitar_performance_actions import TECHNIQUES, effective_techniques, validate_effective_bindings
from guitar_rhythm_beams import beat_origin, beat_ticks
from harmony_v2_guitar import _digest
from measure_row_policy import MAXIMUM_BARS_PER_ROW, MINIMUM_NOTE_MM, RowSpaceError

POLICY_VERSION = 'v2.7'
SOURCE = 'default_right_hand_v2'
PRINT_ROW_MM = previous.PRINT_ROW_MM


def recognition_config_digest():
    return _digest([POLICY_VERSION, previous.recognition_config_digest(), MINIMUM_NOTE_MM, PRINT_ROW_MM])


def window_source(project):
    return shapes.window_source(project, policy_version=POLICY_VERSION)


def plan_song(project, *args, **kwargs):
    plan = previous.plan_song(project, *args, **kwargs)
    shared = project[KEY]['plan']
    recovered = {r['measure'] for r in shared['recovery_events']}
    routes = {b['measure']: b for b in shared['bars']}
    for row in plan['bar_assignments']:
        number = row['measure']
        route = routes.get(number, {})
        if number in recovered and not route.get('confirmed_strum') and row['realization_kind'] == 'template':
            row.update(realization_kind='source_picking', pattern_id='SOURCE_PICKING',
                       reference_pattern_id=row['pattern_id'], picking_grid=route['picking_grid'],
                       continuity_reason='verified_recovery')
        if row['realization_kind'] == 'source_picking' and route:
            row['picking_grid'] = route['picking_grid']
    plan.update(policy_version=POLICY_VERSION, recognition_config_digest=recognition_config_digest(),
                music_omissions=[])
    return plan


def source_ref(note):
    return note.get('source_recovery_ref', note.get('source_picking_ref'))


def is_source_note(note):
    return 'source_picking_ref' in note or 'source_recovery_ref' in note


def _sort_ref(ref):
    return isinstance(ref, str), ref


def allowed_legato_kinds(kind, left, right, *, legacy=False):
    """Return the playable kinds in preference order for two frets on one string."""
    distance = abs(right - left)
    if kind == 'slide':
        fallback = 'hammer_on' if left < right else 'pull_off'
        if not legacy and min(left, right) >= 0 and 1 <= distance <= 3:
            return (kind, fallback) if min(left, right) else (fallback,)
        return (kind,) if min(left, right) >= 1 and 1 <= distance <= 4 else ()
    if kind == 'hammer_on':
        return (kind,) if 0 <= left and 1 <= right - left <= 3 else ()
    if kind == 'pull_off':
        return (kind,) if 0 <= right and 1 <= left - right <= 3 else ()
    return ()


def legato_kind_for_frets(kind, left, right, *, legacy=False):
    return next(iter(allowed_legato_kinds(kind, left, right, legacy=legacy)), None)


def legato_kinds_for_edge(edge, left, right, *, legacy=False):
    kind = edge['kind']
    kinds = allowed_legato_kinds(kind, left, right, legacy=legacy)
    ratio = edge.get('evidence', {}).get('pluck_transient_ratio')
    verified = type(ratio) in (int, float) and isfinite(ratio) and 0. <= ratio <= .40
    return tuple(k for k in kinds if k == kind or verified)


def solve_phrase_v27(groups, clock=None, configuration=None, *, legato_links=None, fixed=(), legacy=False):
    edges = {pair: dict(kind=edge) if isinstance(edge, str) else edge for pair, edge in (legato_links or {}).items()}
    links = {pair: partial(legato_kinds_for_edge, edge, legacy=legacy)
             for pair, edge in edges.items() if edge['kind'] in TECHNIQUES}
    return shapes.solve_phrase(groups, clock, configuration, precise=True, fixed=fixed, legato_links=links)


def _sources(snapshot, guitar, gate, clock, protection, fixed_ticks, lead_voice):
    """Recheck exact shared-plan slots against the recording and the final score gate."""
    from accompaniment_plan_v311 import recording_bar_position
    from accompaniment_policy import uses_v312_plan

    plan = snapshot['plan']
    bars = {b['measure']: b for b in plan['bars']}
    starts = [b['start_tick'] for b in plan['bars']]
    slot_clock = SimpleNamespace(total_ticks=clock.total_ticks, seconds=clock.seconds,
                                 tick=lambda t: recording_bar_position(plan['bars'], starts, clock, round(t*US))[1])
    recorded = {r['id']: r for r in snapshot['observations']['events']}
    measured = uses_v312_plan(snapshot.get('version'))
    resolved = {r['id']: r for r in plan.get('resolved_events', ())} if measured else {}
    noisy = set(plan['replaced_noisy_ids'])
    aligned = {r['observation_ref']: r for r in plan.get('bar_alignments', ()) if r['family'] == 'guitar'}
    fixed_ticks = set(fixed_ticks)
    sealed_blocks = [(r['start_tick'], r['end_tick']) for r in plan['recovery_protection']]
    manual = tuple(protection)
    capo_edges = _capo_edges(guitar)
    quiet_starts = {ceil(clock.tick(a / US) - 1e-6) for a, _ in gate.get('quiet_us', ())}
    timeline = gate['timeline_v38']

    def place(row, ref, observation, raw, recovered):
        t = row['start_tick']
        bar = bars[row['measure']]
        grid = bar['picking_grid']
        if not bar['start_tick'] <= t < bar['end_tick'] or (t - bar['start_tick']) % grid:
            if recovered:
                raise ValueError(f'协议 8 恢复音与最终拨弦网格不符 {ref}')
            return None
        raw = round(clock.seconds(t) * US) if raw is None else raw
        lead = not recovered and _lead_match(dict(row, start_us=raw), lead_voice)
        blocks = sealed_blocks if t in fixed_ticks else [*sealed_blocks, *manual]
        if onset_slot(gate, slot_clock, raw, t, grid=grid, bounds=(t, t+1), lead=lead,
                      barriers=blocks, cuts=capo_edges) != t:
            return None
        window = _inside(timeline, t)
        stop = min(window['end_tick'], plan['terminal_start_tick'], clock.total_ticks,
                   min((a for a in (*quiet_starts, *capo_edges, *(a for a, _ in blocks)) if a > t),
                       default=window['end_tick']))
        duration = max(grid, round((row['end_tick'] - t) / grid) * grid)
        end = min(stop, t + duration)
        if end-t < grid:
            return None
        observed = recorded.get(observation, {})
        evidence = {}
        if measured:
            from accompaniment_plan_v39 import original_candidate

            observed = dict(observed, **resolved.get(observation, {}))
            if observed.get('family'):
                observed = original_candidate(observed, 'guitar') or observed
            evidence = {k: observed[k] for k in ('band_db', 'level_db', 'contrast_db', 'sustain_db') if k in observed}
            evidence['verified_attack'] = not recovered
        return dict(row, id=ref, observation_ref=observation, recovery_ref=ref if recovered else None,
                    start_us=raw, end_tick=end, stop_tick=stop, picking_grid=grid,
                    verified_lead=window['state'] == 'lead_only', views=observed.get('views', ()),
                    rise_db=observed.get('rise_db', 0.), **evidence)

    for row in plan['guitar_onsets']:
        ref = row['observation_ref']
        if ref in noisy or ref not in recorded:
            continue
        if ref in aligned and any(aligned[ref][k] != row[k] for k in ('measure', 'start_tick', 'source_start_us')):
            raise ValueError('协议 8 微抢拍的原始时间或目标小节不符')
        placed = place(row, ref, ref, row['source_start_us'], False)
        if placed:
            yield placed
    for event in plan['recovery_events']:
        ref = next(iter(event['target_observation_refs']), None)
        if ref is not None and (ref in noisy or ref not in recorded):
            continue
        placed = place(event, event['id'], ref, event['source_start_us'], True)
        if placed:
            yield placed


def _groups(project, rows, endpoints):
    guitar = project['arrangements']['guitar']
    harmony = dict(enumerate(project['harmony_v2']['measures'], 1))
    bars = {b['measure']: b for b in project[KEY]['plan']['bars']}
    by_tick = defaultdict(list)
    for row in rows:
        by_tick[row['start_tick']].append(row)
    for t, candidates in sorted(by_tick.items()):
        number = candidates[0]['measure']
        relative = t - bars[number]['start_tick']
        chord = next((e for e in harmony.get(number, {}).get('events', ()) if e['at'] <= relative < e['end_at']), {})
        by_pitch = {}
        priority = lambda r: (r['id'] not in endpoints, r['observation_ref'] is None, -len(r['views']),
                              -r['rise_db'], _sort_ref(r['id']))
        for row in sorted(candidates, key=priority):
            by_pitch.setdefault(row['pitch'], row)
        bass = min(by_pitch)
        selected = sorted(by_pitch.values(), key=lambda r: (r['pitch'] != bass, priority(r)))[:6]
        yield dict(tick=t, rows=sorted(selected, key=lambda r: r['pitch']), chord=chord,
                   capo=capo_at(guitar, t), measure=number, picking_grid=candidates[0]['picking_grid'])


def _write_notes(paths, candidates, *, legacy=False):
    notes, last = [], {}
    for group, shape, position in paths:
        tick = group['tick']
        for row, (string, fret) in zip(group['rows'], shape):
            prior = last.get(string)
            note = dict(id=f'source_pick_{tick}_{string}', start_tick=tick, end_tick=row['end_tick'],
                        string=string, fret=fret, finger=int(fret > 0), hand_position=position,
                        pitch_midi=row['pitch'], section='vocal', role='bass' if row['pitch'] < 52 else 'harmony',
                        source=SOURCE, chord_id=group['chord'].get('chord_id'), recovered=row['recovery_ref'] is not None,
                        picking_grid=row['picking_grid'], picking_measure=group['measure'],
                        picking_stop_tick=row['stop_tick'], velocity=66)
            if row['observation_ref'] is not None:
                note['source_picking_ref'] = row['observation_ref']
            if row['recovery_ref'] is not None:
                note['source_recovery_ref'] = row['recovery_ref']
            if row['verified_lead']:
                note['verified_lead'] = True
            if prior:
                edge = candidates.get((source_ref(prior), row['id']))
                if (edge and prior['end_tick'] >= tick and prior['picking_stop_tick'] > tick
                        and (kinds := legato_kinds_for_edge(edge, prior['fret'], fret, legacy=legacy))):
                    note.update(articulation_origin='left_hand_legato',
                                pending_legato=dict(ref=edge['id'], from_note_id=prior['id'], kind=kinds[0]))
                    if len(kinds) > 1:
                        note['pending_legato']['fallback_kind'] = kinds[1]
                prior['end_tick'] = min(tick, prior['end_tick'])
            notes.append(note)
            last[string] = note
    return notes


def _print_geometry():
    parent = str(Path(__file__).resolve().parents[1] / 'HTML')
    sys.path.insert(0, parent)
    try:
        from printing import performance
    finally:
        sys.path.pop(0)
    return performance


def _spacing_choices(columns, fixed, endpoints, bar, evidence, *, legacy=False):
    beat = beat_ticks(bar['meter'])
    origin = beat_origin(bar['start_tick'], bar['end_tick'], beat, bar.get('pickup', False))
    bass, pulse, eligible = set(), set(), []
    for t, group in sorted(columns.items()):
        slot = (t-origin)//beat
        first = slot not in pulse
        has_bass = any(n['role'] == 'bass' or n['string'] >= 5 for n in group)
        keep_bass = has_bass and (not legacy or slot not in bass)
        pulse.add(slot)
        if keep_bass:
            bass.add(slot)
        if first or keep_bass or t in fixed or any(n['id'] in endpoints or not is_source_note(n) for n in group):
            continue
        ranked = [evidence.get(source_ref(n), {}) for n in group]
        rank = (sum(r.get('observation_ref') is not None for r in ranked), len(ranked),
                max(len(r.get('views', ())) for r in ranked), max(r.get('rise_db', 0.) for r in ranked), t)
        eligible.append((rank, t, group))
    return sorted(eligible)


def _fit_legacy_spacing(notes, rows, project, fixed_ticks):
    """Reproduce the pre-calibration omissions of already signed editions."""
    bars = project[KEY]['plan']['bars']
    starts = [b['start_tick'] for b in bars]
    lengths = [b['end_tick'] - b['start_tick'] for b in bars]
    performance = _print_geometry()
    from printing.notation import text_width
    from printing.vertical_profile import LYRIC_FONT

    units_to_mm = performance.REFERENCE_MM / performance.WIDTH
    row_mm = 210 - 2 * performance.SIDE_MM - units_to_mm * (performance.LEFT + performance.RIGHT + performance.ROW_TAIL)
    lyrics = defaultdict(float)
    fixed = defaultdict(set)
    vocal = project['accepted_vocal_project']
    for row in vocal['events']:
        t = row['start_tick']
        if not (label := (row.get('lyric') or {}).get('text')):
            continue
        i = bisect_right(starts, t) - 1
        if i >= 0:
            fixed[i].add(t)
            width = (text_width(label, LYRIC_FONT) + 1.6) * performance.VOICE_SCALE * units_to_mm
            lyrics[i] += max(0., width - MINIMUM_NOTE_MM)
    for t in fixed_ticks:
        i = bisect_right(starts, t) - 1
        if i >= 0:
            fixed[i].add(t)
    endpoints = {i for n in notes if 'pending_legato' in n for i in (n['id'], n['pending_legato']['from_note_id'])}
    by_bar = defaultdict(lambda: defaultdict(list))
    for n in notes:
        by_bar[bisect_right(starts, n['start_tick']) - 1][n['start_tick']].append(n)
    meters = {b['number']: b for b in vocal['timing']['measure_timeline']}
    by_ref = {r['id']: r for r in rows}
    removed, decisions = set(), []
    for i, columns in by_bar.items():
        length = lengths[i]
        width = max((row_mm * length / sum(lengths[j:j+3])
                     for j in range(max(0, i-2), min(i+1, len(bars)-2))), default=row_mm/3)
        harmony = project.get('harmony_v2', {}).get('measures', ())
        grips = harmony[i].get('events', ()) if i < len(harmony) else ()
        chart_space = [performance.chart_half_width(dict(name=g['shape_name'], frets=g['frets']), '')
                       for g in grips if g.get('shape_name') and g.get('frets')]
        if len(chart_space) > 1:
            width -= units_to_mm * sum(a + b + 1.5 for a, b in zip(chart_space, chart_space[1:])) * .25
        count = len(columns.keys() | fixed[i])
        techniques = sum(n.get('pending_legato') is not None for group in columns.values() for n in group)
        technique_space = techniques * (11 * units_to_mm - MINIMUM_NOTE_MM)
        excess = ceil((count * MINIMUM_NOTE_MM + lyrics[i] + technique_space - width) / MINIMUM_NOTE_MM)
        if excess <= 0:
            continue
        bar = meters[bars[i]['measure']]
        for _, t, group in _spacing_choices(columns, fixed[i], endpoints, bar, by_ref, legacy=True)[:excess]:
            removed.update(n['id'] for n in group)
            decisions.append(dict(measure=bars[i]['measure'], start_tick=t, reason='print_spacing',
                                  evidence_refs=[source_ref(n) for n in group]))
    return [n for n in notes if n['id'] not in removed], decisions


def _spacing_evidence(snapshot):
    observations = {r['id']: dict(r, observation_ref=r['id']) for r in snapshot['observations']['events']}
    evidence = dict(observations)
    for r in snapshot['plan']['recovery_events']:
        ref = next(iter(r['target_observation_refs']), None)
        evidence[r['id']] = observations.get(ref, {})
    return evidence


def _replay_legacy_picking_spacing(notes, project, fixed_ticks):
    """Check older cuts made during direct picking, before the final A4 pass."""
    bars = project['accepted_vocal_project']['timing']['measure_timeline']
    by_bar = defaultdict(lambda: defaultdict(list))
    starts = [b['start_tick'] for b in bars]
    for n in notes:
        by_bar[bisect_right(starts, n['start_tick']) - 1][n['start_tick']].append(n)
    locked = set(fixed_ticks) | {n['start_tick'] for n in project['accepted_vocal_project'].get('events', ())
                               if (n.get('lyric') or {}).get('text')}
    endpoints = {i for n in notes if 'pending_legato' in n for i in (n['id'], n['pending_legato']['from_note_id'])}
    eligible = {t: (bars[i]['number'], group) for i, columns in by_bar.items()
                for _, t, group in _spacing_choices(columns, locked, endpoints, bars[i], {}, legacy=True)}
    discarded, applied = set(), []
    for row in project['_bound_picking_spacing']:
        match = eligible.get(row['start_tick'])
        if match and match[0] == row['measure'] and row['evidence_refs'] == _spacing_refs(match[1]):
            discarded.update(n['id'] for n in match[1])
            applied.append(row)
    return [n for n in notes if n['id'] not in discarded], applied


def _omit_spacing_notes(guitar, rows):
    from accompaniment_policy import uses_v312_plan

    removed = {n['id'] for group in rows for n in group}
    for field in ('default_pattern_actions', 'attack_events'):
        guitar[field] = [e for e in guitar.get(field, ()) if not removed.intersection(e['note_ids'])]
    guitar['notes'] = [n for n in guitar['notes'] if n['id'] not in removed]
    if uses_v312_plan(guitar.get('default_right_hand_policy_version')):
        from default_guitar_song_plan_v28 import rebuild_picking_actions as rebuild

        rebuild(guitar)
    else:
        rebuild_picking_actions(guitar)


def _record_spacing(guitar, omissions):
    plan = guitar['default_right_hand_plan']
    plan['picking_spacing_omissions'] = sorted(plan.get('picking_spacing_omissions', []) + omissions,
                                              key=lambda r: r['start_tick'])


def _spacing_edition(project, groups):
    guitar = project['arrangements']['guitar']
    trial = dict(guitar, notes=[dict(n) for n in guitar['notes']],
                 default_right_hand_plan=dict(guitar['default_right_hand_plan']))
    if guitar.get('default_right_hand_policy_version') == 'v2.8':
        trial['default_right_hand_plan'] = deepcopy(trial['default_right_hand_plan'])
    _omit_spacing_notes(trial, groups)
    return dict(project, arrangements=dict(project['arrangements'], guitar=trial))


def _commit_spacing(guitar, edition, omissions):
    trial = edition['arrangements']['guitar']
    _record_spacing(trial, omissions)
    plan = guitar['default_right_hand_plan']
    plan.update(trial['default_right_hand_plan'])
    guitar.update(trial, default_right_hand_plan=plan)


def _spacing_refs(group):
    return [source_ref(n) if source_ref(n) is not None else n['id'] for n in group]


def replay_final_spacing(project, snapshot, omissions, techniques):
    """Apply signed musical cuts without loading the local print geometry."""
    from guitar_finger_continuity import validate_finger_continuity
    from guitar_variable_repeat import measure_timeline

    guitar = project['arrangements']['guitar']
    current = guitar['default_right_hand_plan'].get('picking_spacing_omissions', ())
    if not isinstance(omissions, list) or any(r not in omissions for r in current):
        raise ValueError('A4 删列记录缺失或提前删列不符')
    if not omissions:
        return
    bars = measure_timeline(project)
    by_measure = {b['number']: b for b in bars}
    observed = _spacing_evidence(snapshot)
    live = defaultdict(list)
    for note in guitar['notes']:
        live[note['start_tick']].append(note)
    groups, remaining, visited = [], [], set()
    for row in omissions:
        if not isinstance(row, dict):
            raise ValueError('A4 删列记录结构无效')
        tick = row.get('start_tick')
        bar = by_measure.get(row.get('measure'))
        if (type(tick) is not int or tick in visited or row.get('reason') != 'print_spacing'
                or bar is None or not bar['start_tick'] <= tick < bar['end_tick']):
            raise ValueError('A4 删列的拍位或小节不符')
        visited.add(tick)
        if row in current:
            if live.get(tick):
                raise ValueError('A4 提前删列仍有发声音符')
            continue
        group = live.get(tick)
        if (not group or row.get('evidence_refs') != _spacing_refs(group)
                or any(is_source_note(n) and source_ref(n) not in observed for n in group)):
            raise ValueError('A4 删列与原拨弦观测引用不符')
        groups.append(group)
        remaining.append(row)
    legacy = snapshot.get('acoustic_v311', {}).get('version') == LEGACY_FEATURE_VERSION
    _check_spacing_removal(project, bars, groups, legacy=legacy)
    if not groups:
        return
    edition = _spacing_edition(project, groups)
    trial = edition['arrangements']['guitar']
    voice = project['accepted_vocal_project']
    if trial.get('instrumental_techniques', []) != techniques:
        from instrumental_techniques import plan_instrumental_techniques_v2

        plan_instrumental_techniques_v2(dict(edition, **{KEY: snapshot}))
    check = validate_finger_continuity(trial, voice)
    if not check['valid'] or trial.get('instrumental_techniques', []) != techniques:
        raise ValueError('A4 绑定删列与连续指法或技巧不符')
    validate_effective_bindings(trial)
    _commit_spacing(guitar, edition, remaining)


def _spacing_technique_columns(guitar, groups):
    techniques = effective_techniques(guitar)
    if not techniques:
        return set()
    notes = {n['id']: n for n in guitar['notes']}
    spans = []
    for technique in techniques:
        start = notes[technique['from_note_id']]['start_tick']
        target = notes[technique['to_note_id']]
        # The target frame is checked too. A hammer reserves the lower finger until release.
        end = target['end_tick'] if technique['kind'] == 'hammer_on' else target['start_tick'] + 1
        spans.append((start, end))
    return {group[0]['start_tick'] for group in groups
            if any(a < n['end_tick'] and n['start_tick'] < z for n in group for a, z in spans)}


def _spacing_protection(project):
    from guitar_performance_actions import technique_endpoint_note_ids

    guitar = project['arrangements']['guitar']
    regions, fixed = protected_plucks(project)
    fixed.update(e['start_tick'] for e in guitar.get('selected_pattern_actions', ()))
    fixed.update(e['start_tick'] for e in guitar.get('default_pattern_actions', ()) if e.get('strong'))
    protected = technique_endpoint_note_ids(guitar)
    protected.update(n['id'] for n in guitar['notes'] if n.get('verified_lead') or
                     any(a < n['end_tick'] and n['start_tick'] < z for a, z in regions))
    return fixed, protected


def _check_spacing_removal(project, bars, groups, *, legacy=False):
    fixed, protected = _spacing_protection(project)
    starts = [b['start_tick'] for b in bars]
    wanted = {group[0]['start_tick']: {n['id'] for n in group} for group in groups}
    touched = {bisect_right(starts, tick)-1 for tick in wanted}
    columns = {i: defaultdict(list) for i in touched}
    for n in project['arrangements']['guitar']['notes']:
        tick = n['start_tick']
        i = bisect_right(starts, tick)-1
        if i in columns:
            columns[i][tick].append(n)
    eligible = {tick: {n['id'] for n in group} for i, cols in columns.items()
                for _, tick, group in _spacing_choices(cols, fixed, protected, bars[i], {}, legacy=legacy)}
    if any(ids != eligible.get(tick) for tick, ids in wanted.items()):
        raise ValueError('A4 删列涉及受保护的拨弦')


def _fit_legacy_final_spacing(project, snapshot):
    """Replay the A4 checks used before calibration for an already signed edition."""
    from guitar_variable_repeat import measure_timeline
    from guitar_performance_actions import relative_rows

    guitar = project['arrangements']['guitar']
    bars = measure_timeline(project)
    if len(bars) < 3:
        return True
    starts = [b['start_tick'] for b in bars]
    columns = [defaultdict(list) for _ in bars]
    for n in guitar['notes']:
        columns[bisect_right(starts, n['start_tick']) - 1][n['start_tick']].append(n)
    dense = {i for i, cols in enumerate(columns) if len(cols) >= 17
             and any(is_source_note(n) for group in cols.values() for n in group)}
    if not dense:
        return True
    performance = _print_geometry()
    from printing.lyric_fit import NORMAL_PT

    native = performance.original_layers(project, bars)
    voices = [performance.VocalMeasure(layer, .05 / NORMAL_PT) for layer in native]
    techniques = effective_techniques(guitar)
    fixed, protected = _spacing_protection(project)
    overlapping = _spacing_technique_columns(guitar, (group for cols in columns for group in cols.values()))
    fixed.update(overlapping)
    evidence = _spacing_evidence(snapshot)
    choices, measures, changes = [], [], []
    harmony = project.get('harmony_v2', {}).get('measures', ())
    for i, (bar, cols) in enumerate(zip(bars, columns)):
        a, z = bar['start_tick'], bar['end_tick']
        choices.append(_spacing_choices(cols, fixed | {a + t for t in voices[i].main_x}, protected, bar,
                                        evidence, legacy=True))
        grips = [dict(at=g['at'], grip=dict(name=g['shape_name'], frets=g['frets']))
                 for g in (harmony[i]['events'] if i < len(harmony) else ()) if g.get('shape_name') and g.get('frets')]
        changes.append({g['at'] for g in grips})
        measures.append(dict(notes=[dict(at=t-a, string=n['string'], fret=n['fret'])
                                    for t, group in cols.items() for n in group], grips=grips,
                             techniques=relative_rows(techniques, a, z)))
    staff_width = performance.WIDTH * (210 - 2*performance.SIDE_MM) / performance.REFERENCE_MM
    block = dict(starts=[0], length=len(bars), name='')
    form = dict(measures=measures, align_staff_ends=True)
    removed, omissions = set(), []
    for start in sorted({j for i in dense for j in range(max(0, i-2), min(i+1, len(bars)-2))}):
        end = start + 3
        pending = sorted((rank, i, tick, group) for i in range(start, end) for rank, tick, group in choices[i]
                         if group[0]['id'] not in removed)
        args = (block, start, end, form, bars, voices, changes, staff_width)
        for _, i, tick, group in pending:
            if performance.fit_row(*args, flexible=True, elastic=True):
                break
            removed.update(n['id'] for n in group)
            measures[i]['notes'] = [n for n in measures[i]['notes'] if n['at'] != tick-starts[i]]
            omissions.append(dict(measure=bars[i]['number'], start_tick=tick, reason='print_spacing',
                                  evidence_refs=[source_ref(n) for n in group]))
        if overlapping and not performance.fit_row(*args, flexible=True, elastic=True):
            return False
    if removed:
        from guitar_finger_continuity import validate_finger_continuity

        groups = [group for cols in columns for group in cols.values() if group[0]['id'] in removed]
        _check_spacing_removal(project, bars, groups, legacy=True)
        edition = _spacing_edition(project, groups)
        if not validate_finger_continuity(edition['arrangements']['guitar'], project['accepted_vocal_project'])['valid']:
            return False
        kept = [{t: group for t, group in cols.items() if group[0]['id'] not in removed} for cols in columns]
        try:
            performance.html_document(edition, _spacing_form(edition, bars, kept), bars, 210., '', native=native)
        except RowSpaceError:
            return False
        _check_spacing_removal(project, bars, groups, legacy=True)
        _commit_spacing(guitar, edition, omissions)
    return True


def _spacing_form(project, bars, columns):
    from guitar_performing_score import build
    from shared_original_picking import note_row, performed

    form = build(project)
    if form is not None:
        return form
    guitar = project['arrangements']['guitar']
    harmony = project.get('harmony_v2', {}).get('measures', ())
    measures = []
    for i, (bar, cols) in enumerate(zip(bars, columns)):
        start, end = bar['start_tick'], bar['end_tick']
        grips = [dict(at=g['at'], end_at=g.get('end_at', end-start),
                      grip=dict(name=g['shape_name'], frets=g['frets'], capo=capo_at(guitar, start+g['at']),
                                barre=g.get('barre')))
                 for g in (harmony[i]['events'] if i < len(harmony) else ()) if g.get('shape_name') and g.get('frets')]
        notes = [performed(note_row(n, start)) for tick in sorted(cols) for n in cols[tick]]
        measures.append(dict(notes=notes, grips=grips))
    return dict(version=1, measures=measures, groups=[], write_repeated_bars=True,
                blocks=[dict(starts=[0], length=len(bars), name='')], route=[dict(block=0, visit=0)])


def _spacing_rests(form, bars, voices):
    """Match the rest grouping in performance.content, including carried notes."""
    carrying = set()
    for i, measure in enumerate(form['measures']):
        sweeps = {e['at'] for e in measure.get('actions', ()) if e['kind'] == 'strum'}
        stop = max((bars[i]['start_tick'] + n['at'] + n['length'] for n in measure['notes']
                    if n['at'] not in sweeps), default=0)
        j = i + 1
        while j < len(bars) and bars[j]['start_tick'] < stop:
            carrying.add(j)
            j += 1
    return [i for i, (bar, measure, voice) in enumerate(zip(bars, form['measures'], voices, strict=True))
            if not (measure['grips'] or measure['notes'] or i in carrying or voice.sung)
            and bar['end_tick'] - bar['start_tick'] == bar['meter'][0] * 1920 / bar['meter'][1]]


def _spacing_printer(performance, native):
    """Run the frozen printer with private caches for this one spacing search."""
    from printing.lyric_fit import NORMAL_PT
    from printing.performance_voice import LYRIC_FONT, NS, VOICE_SCALE, text_width

    sources = {id(layer): layer for layer in native}
    lyric_sources = {i for i, layer in sources.items() if 'data-lyric=' in layer['svg']
                     or any('data-unpitched-lyric=' in cue for cue in layer['cues'])}

    @cache
    def drawn_voice(identity, scale):
        return performance.VocalMeasure(sources[identity], scale)

    def lyric_geometry(words, scale):
        bounds = {}
        size = float(f'{LYRIC_FONT*scale:.8f}')
        for tick, offset, word in words:
            half = text_width(word, size)*.5+.8
            lo, hi = (offset-half)*VOICE_SCALE, (offset+half)*VOICE_SCALE
            previous = bounds.get(tick)
            bounds[tick] = (lo, hi) if previous is None else (min(lo, previous[0]), max(hi, previous[1]))
        marks = [(tick, *limits) for tick, limits in sorted(bounds.items())]
        return marks, [(a, b, hi-lo+.75) for (a, _, hi), (b, lo, _) in zip(marks, marks[1:])]

    @cache
    def lyric_layer(identity):
        normal = drawn_voice(identity, 1.)
        words = []
        for node in [*normal.layer.iter(NS+'text'), *normal.cues]:
            if node.get('data-lyric') is not None:
                x = float(node.get('x'))
                anchor = normal.closest(x)
                words.append((normal.ticks[anchor], normal.offsets[anchor]+x-anchor, node.text or ''))
        bounds, gaps = lyric_geometry(words, 1.)
        # Retain overlapping non-lyric entries when a lyric happened to have
        # exactly the same measured box or separation.
        static_bounds = list((Counter(normal.bounds)-Counter(bounds)).elements())
        static_gaps = list((Counter(normal.separations)-Counter(gaps)).elements())
        return words, static_bounds, static_gaps

    @cache
    def sized_voice(identity, scale):
        normal = drawn_voice(identity, 1.)
        if scale == 1.:
            return normal
        words, static_bounds, static_gaps = lyric_layer(identity)
        bounds, gaps = lyric_geometry(words, scale)

        def draw(*args, **kwargs):
            return drawn_voice(identity, scale).draw(*args, **kwargs)

        return SimpleNamespace(source=normal.source, sung=normal.sung, cues=normal.cues,
                               main_x=normal.main_x, attacks=normal.attacks, bounds=static_bounds+bounds,
                               separations=static_gaps+gaps, draw=draw)

    def voice(source, scale=1.):
        identity = id(source)
        return sized_voice(identity, scale if identity in lyric_sources else 1.)

    def bind(fn, **dependencies):
        # A private namespace keeps concurrent prints on their own inputs.
        return FunctionType(fn.__code__, fn.__globals__ | dependencies, fn.__name__, fn.__defaults__, fn.__closure__)

    @cache
    def fret_width(fret):
        return performance.tab_half_width({'fret': fret})

    def tab_width(note):
        return fret_width(note.get('fret', 0))

    subdivisions = bind(performance.place_subdivisions, tab_half_width=tab_width)
    minimum = (MINIMUM_NOTE_MM+.04) * performance.WIDTH / performance.REFERENCE_MM

    @cache
    def tab_space(notes, techniques, flexible):
        # A row has at least this much ink to place even with the lyrics and
        # charts out of the way. Each stroke must leave a gap before the barline.
        previous = {}
        links = {b: (a, 13.5 if max(f, g) >= 10 else 11.) for a, b, f, g in techniques}
        distance, span = {}, -minimum
        for at, string, fret in sorted(notes):
            if at not in distance:
                span += minimum
                if at in links and links[at][0] in distance:
                    source, gap = links[at]
                    span = max(span, distance[source]+gap)
            if flexible:
                half = fret_width(fret)-.5
                if string in previous:
                    tick, width = previous[string]
                    if tick < at:
                        span = max(span, distance[tick]+width+half+.6)
                previous[string] = at, half
            distance[at] = span
        return span+minimum

    @cache
    def width_floor(timeline, shapes, flexible):
        scale = 0.
        for duration, (notes, _, techniques) in zip(timeline, shapes):
            scale = max(scale, tab_space(notes, techniques, flexible)/duration)
            if notes and not flexible:
                ticks = sorted({n[0] for n in notes} | {duration})
                scale = max(scale, minimum/min(b-a for a, b in zip(ticks, ticks[1:])))
        return sum(timeline)*scale + performance.LEFT + performance.RIGHT + performance.ROW_TAIL

    row_cache, measure_keys = {}, {}
    voice_keys, voice_geometries = {}, {}
    subdivision_cache, note_keys, note_geometries = {}, {}, {}

    def voice_key(layer):
        identity = id(layer)
        if identity not in voice_keys:
            geometry = (layer.sung, tuple(layer.main_x), tuple(layer.bounds),
                        tuple(layer.separations), frozenset(layer.attacks))
            voice_keys[identity] = voice_geometries.setdefault(geometry, len(voice_geometries))
        return voice_keys[identity]

    def place(voices, measure, duration, beat, scale, right_edge=None, flexible=False, chart_widths=None,
              next_chart_left=None, elastic=False):
        identity = id(measure)
        if identity not in note_keys:
            geometry = (tuple((n['at'], n['string'], n['fret']) for n in measure['notes']),
                        tuple(h['at'] for h in measure['grips']),
                        tuple((t['at'], t['target_at'], t['from_fret'], t['to_fret'])
                              for t in measure.get('techniques', ())))
            note_keys[identity] = measure, note_geometries.setdefault(geometry, len(note_geometries))
        key = (note_keys[identity][1], tuple(voice_key(v) for v in voices), duration, beat, scale,
               right_edge, flexible, tuple(sorted((chart_widths or {}).items())), next_chart_left, elastic)
        if key not in subdivision_cache:
            subdivision_cache[key] = subdivisions(voices, measure, duration, beat, scale, right_edge, flexible,
                                                  chart_widths, next_chart_left, elastic)
        return subdivision_cache[key]

    fit_geometry = bind(performance.fit_row, tab_half_width=tab_width, place_subdivisions=place)

    def fit_row(block, first, end, form, bars, voices, changes, width, flexible=False, elastic=False):
        # fit_row uses note coordinates, chart geometry and technique insets.
        # Durations and actions are used by the printer when it groups rests and draws the row.
        identity = id(form)
        if identity not in measure_keys:
            keys = [(
                tuple((n['at'], n['string'], n['fret']) for n in m['notes']),
                tuple((e['at'], performance.grip_key(e['grip'])) for e in m['grips']),
                tuple((t['at'], t['target_at'], t['from_fret'], t['to_fret']) for t in m.get('techniques', ())),
            ) for m in form['measures']]
            measure_keys[identity] = form, keys
        _, keys = measure_keys[identity]
        starts = tuple(block['starts'])
        main = tuple(range(starts[0]+first, starts[0]+end))
        timeline = tuple(bars[i]['end_tick']-bars[i]['start_tick'] for i in main)
        shapes = tuple(keys[i] for i in main)
        if (not form.get('shared_original_picking') or len(starts) == 1) and width < width_floor(
                timeline, shapes, flexible) - 1e-4:
            return None
        visits = [tuple(range(s+first, s+end)) for s in starts]
        vocal_keys = tuple(tuple(voice_key(voices[i]) for i in visit) for visit in visits
                           if any(voices[i].sung for i in visit))
        shared = form.get('shared_original_picking')
        shape_keys = tuple(tuple(keys[i] for i in visit) for visit in visits) if shared else shapes
        key = (block['name'], timeline, tuple(tuple(bars[i]['meter']) for i in main), width, flexible, elastic,
               form.get('align_staff_ends'), shared, shape_keys, vocal_keys,
               tuple(tuple(frozenset(changes[i]) for i in visit) for visit in visits))
        if key not in row_cache:
            result = fit_geometry(block, first, end, form, bars, voices, changes, width,
                                  flexible=flexible, elastic=elastic)
            row_cache[key] = None if result is None else result[1:]
        result = row_cache[key]
        return None if result is None else (end, *result)

    def feasible_rows(count, fit):
        # The published fitter can use a row if it fits at the normal size
        # or the minimum lyric size. Its other sizes only rank feasible rows.
        def stops(a):
            return iter(range(min(count, a+MAXIMUM_BARS_PER_ROW), a+2, -1))

        dead = set()
        path = [(0, stops(0), None)]
        while path:
            a, candidates, _ = path[-1]
            z = next(candidates, None)
            if z is None:
                dead.add(a)
                path.pop()
            elif z not in dead and (z == count or count-z >= 3):
                row = fit(a, z, NORMAL_PT) or fit(a, z, .05)
                if row is not None:
                    if z == count:
                        return [entry for _, _, entry in path[1:]] + [(a, z, row)]
                    path.append((z, stops(z), (a, z, row)))
        raise RowSpaceError('谱行无法满足完整小节与符号间距')

    lyric_probe = SimpleNamespace(NORMAL_PT=NORMAL_PT, fit_lyric_rows=feasible_rows)
    builtin = performance.four_bar_rows.__builtins__

    def import_for_probe(name, globals=None, locals=None, fromlist=(), level=0):
        # four_bar_rows imports its lyric policy locally. Only the private
        # probe uses the feasibility policy and the complete print uses the original.
        if level == 1 and name == 'lyric_fit':
            return lyric_probe
        return builtin['__import__'](name, globals, locals, fromlist, level)

    kwargs = dict(fit_row=fit_row, VocalMeasure=voice)
    probe = bind(performance.four_bar_rows, **kwargs, __builtins__=builtin | {'__import__': import_for_probe})
    rows = bind(performance.four_bar_rows, **kwargs)
    content = bind(performance.content, four_bar_rows=rows)
    render = bind(performance.html_document, content=content, VocalMeasure=voice)
    return probe, render, [voice(layer) for layer in native]


def fit_final_spacing(project, snapshot):
    """Commit A4 omissions only after the revised guitar and native print both pass."""
    if (snapshot.get('acoustic_v311', {}).get('version') == LEGACY_FEATURE_VERSION
            and _fit_legacy_final_spacing(project, snapshot)):
        return
    from guitar_tab_marks import performance_print_view
    from guitar_variable_repeat import measure_timeline
    guitar = project['arrangements']['guitar']
    bars = measure_timeline(project)
    if len(bars) < 3 or not any(is_source_note(n) for n in guitar['notes']):
        return
    starts = [b['start_tick'] for b in bars]
    columns = [defaultdict(list) for _ in bars]
    for n in guitar['notes']:
        t = n['start_tick']
        columns[bisect_right(starts, t)-1][t].append(n)
    performance = _print_geometry()
    native = performance.original_layers(project, bars)
    layout_rows, render_document, voices = _spacing_printer(performance, native)
    form = _spacing_form(project, bars, columns)
    source_form = form
    if guitar.get('instrumental_techniques') and '_technique_sources' not in form:
        source_form = performance_print_view(form, bars, guitar)
    capos = [capo_at(guitar, start) for start in starts]
    shared = project['shared_analysis']
    harmony = guitar.get('readable_harmony') or shared.get('arranged_harmony') or shared.get('harmony', [])
    staff_width = performance.WIDTH * (210. - 2*performance.SIDE_MM) / performance.REFERENCE_MM
    sections = shared.get('sections', [])
    review = performance.confirmed_form(project)
    base = dict(performance.four_bar_form(source_form, bars, capos), align_staff_ends=True)

    def context(view):
        windows = performance.grip_windows(view, bars, guitar, harmony)
        changes = performance.grip_changes(view, bars, windows)
        route = performance.ReadingRoute(view, sections, bars, review)
        return changes, route.order, performance.StaffSigns(route)

    changes, order, signs = context(base)
    visits = {s+j: block['starts'][0]+j for block in source_form['blocks']
              for s in block['starts'] for j in range(block['length'])} if source_form.get('shared_original_picking') == 2 else {}

    def trial_form(omitted):
        measures = source_form['measures']
        if omitted:
            cuts = defaultdict(set)
            for tick in omitted:
                i = by_tick[tick][0]
                if visits.get(i, i) == i:
                    cuts[i].add(tick-starts[i])
            measures = list(measures)
            for i, measure in enumerate(measures):
                ats = cuts.get(visits.get(i, i))
                if ats:
                    row = dict(measure, notes=[n for n in measure['notes'] if n['at'] not in ats])
                    if any(e['at'] in ats for e in measure.get('actions', ())):
                        row['actions'] = [e for e in measure['actions'] if e['at'] not in ats]
                    measures[i] = row
        view = (dict(performance.four_bar_form(dict(source_form, measures=measures), bars, capos),
                     align_staff_ends=True) if omitted else base)
        return dict(view, full_bar_rests=_spacing_rests(view, bars, voices))

    def check_rows(omitted):
        view = trial_form(omitted)
        row_changes, row_order, row_signs = (changes, order, signs) if view['blocks'] == base['blocks'] else context(view)
        try:
            plans = layout_rows(row_order, view, bars, voices, row_changes, staff_width, row_signs)
        except RowSpaceError:
            return None
        return plans, view['blocks']

    fixed, protected = _spacing_protection(project)
    evidence = _spacing_evidence(snapshot)
    choices = sorted((rank, t, i) for i, (bar, cols) in enumerate(zip(bars, columns))
                     for rank, t, _ in _spacing_choices(cols, fixed, protected, bar, evidence))
    by_tick = {t: (i, columns[i][t]) for _, t, i in choices}

    def render_trial(omitted, render=render_document, *, edition=None):
        if not omitted:
            return render(project, form, bars, 210., '', native=native)
        if edition is None:
            edition = _spacing_edition(project, (by_tick[t][1] for t in omitted))
        live = {n['id']: n for n in edition['arrangements']['guitar']['notes']}
        kept = [{t: keep for t, group in cols.items()
                 if (keep := [live[n['id']] for n in group if n['id'] in live])} for cols in columns]
        edition_form = _spacing_form(edition, bars, kept)
        return render(edition, edition_form, bars, 210., '', native=native)

    def group_choices(parts, blocks, removed):
        indexes = {s + j for k, a, z in parts for s in blocks[k]['starts'] for j in range(a, z)}
        return [t for _, t, i in choices if i in indexes and t in removed]

    def minimize(removed, fits):
        for _, tick, _ in reversed(choices):
            if tick in removed and fits(removed - {tick}):
                removed.remove(tick)
        return removed

    def smallest_prefix(removed, fits):
        if not removed:
            return removed
        # Start with columns in the densest bars and spread cuts among
        # equally dense bars before taking a second column from any of them.
        by_bar = defaultdict(list)
        for rank, tick, i in choices:
            if tick in removed:
                by_bar[i].append((rank, tick))
        priority = [tick for _, _, tick in sorted(
            (j-len(columns[i]), rank, tick)
            for i, rows in by_bar.items() for j, (rank, tick) in enumerate(rows))]
        lo, hi = 0, len(priority)
        while hi-lo > 1:
            middle = (lo+hi)//2
            if fits(set(priority[:middle])):
                hi = middle
            else:
                lo = middle
        return set(priority[:hi])

    short_gaps = [sum(b-a < 2*FINE_GRID for a, b in pairwise(sorted(cols))) for cols in columns]
    dense_run = any(min(a, b) >= 8 for a, b in pairwise(short_gaps))
    # A long run of short intervals is worth checking before asking for the
    # full print. Otherwise the successful first render is the final check.
    if not dense_run or check_rows(set()) is not None or not by_tick:
        try:
            render_trial(set())
            return
        except RowSpaceError:
            if not by_tick:
                raise

    from guitar_finger_continuity import validate_finger_continuity
    voice = project['accepted_vocal_project']
    overlapping = _spacing_technique_columns(guitar, (group for _, group in by_tick.values()))

    @cache
    def playable(omitted, replan):
        if not omitted:
            return True
        trial = dict(guitar, notes=[n for n in guitar['notes'] if n['start_tick'] not in omitted])
        return validate_finger_continuity(trial, voice, techniques=[] if replan else None)['valid']

    def choose(available, *, replan=False):
        def add_playable(ticks, removed):
            candidate = removed.union(ticks)
            if playable(frozenset(candidate), replan):
                return candidate
            if len(ticks) == 1:
                return removed
            middle = len(ticks)//2
            return add_playable(ticks[middle:], add_playable(ticks[:middle], removed))

        # If a batch exposes a new chart barre, keep splitting it to find
        # columns that can be removed together without creating that conflict.
        seed = add_playable([t for _, t, _ in choices if t in available], set())
        if not seed:
            return None

        def fits_rows(omitted):
            # The untrimmed score already failed the initial layout check.
            return bool(omitted) and check_rows(omitted) is not None and playable(frozenset(omitted), replan)

        fitted = check_rows(seed)
        if fitted is not None:
            plans, blocks = fitted
            removed = seed
            if blocks == base['blocks']:
                keep = seed.copy()
                for parts, row_voices in plans:
                    group = group_choices([(k, a, fit[0]) for k, a, fit in parts], blocks, keep)
                    if not group:
                        continue
                    restored = keep.difference(group)
                    view = trial_form(restored)
                    if view['blocks'] == blocks and all(
                            performance.fit_row(blocks[k], a, fit[0], view, bars, row_voices, changes, fit[-1],
                                                flexible=True, elastic=True) for k, a, fit in parts):
                        keep = restored
                if fits_rows(keep):
                    removed = keep
            removed = minimize(smallest_prefix(removed, fits_rows), fits_rows)
            if replan:
                return removed, None
            edition = _spacing_edition(project, (by_tick[t][1] for t in removed))
            report = validate_finger_continuity(edition['arrangements']['guitar'], voice)
            if report['valid']:
                try:
                    _, _, _, _, printed = render_trial(removed, performance.html_document, edition=edition)
                    if printed['blocks'] == trial_form(removed)['blocks']:
                        return removed, edition
                except RowSpaceError:
                    pass

        if replan:
            # Invalid links can impose spacing that disappears after re-planning.
            return seed, None

        # A rebuilt repeat route can fit differently from its lightweight probe.
        def fits_exact(omitted):
            if not playable(frozenset(omitted), replan):
                return False
            try:
                render_trial(omitted, performance.html_document)
            except RowSpaceError:
                return False
            return True

        if fits_exact(seed):
            return minimize(smallest_prefix(seed, fits_exact), fits_exact), None

    chosen = choose(by_tick.keys() - overlapping)
    replan = chosen is None and bool(overlapping)
    if replan:
        chosen = choose(by_tick.keys(), replan=True)
    if chosen is None:
        raise RowSpaceError('A4 无法在保留受保护拨弦并满足连续指法的条件下排下')
    removed, edition = chosen
    if not removed:
        return
    groups = [by_tick[t][1] for t in removed]
    if edition is None:
        edition = _spacing_edition(project, groups)
        trial = edition['arrangements']['guitar']
        if replan:
            from instrumental_techniques import plan_instrumental_techniques_v2

            plan_instrumental_techniques_v2(dict(edition, **{KEY: snapshot}))
            validate_effective_bindings(trial)
        report = validate_finger_continuity(trial, voice)
        if not report['valid']:
            raise ValueError(str(report['errors'][:4]))
        render_trial(removed, performance.html_document, edition=edition)
    omissions = [dict(measure=bars[i]['number'], start_tick=t, reason='print_spacing',
                      evidence_refs=_spacing_refs(group))
                 for t in sorted(removed) for i, group in [by_tick[t]]]
    _check_spacing_removal(project, bars, groups)
    _commit_spacing(guitar, edition, omissions)


def _right_hand_actions(notes, other_ticks=(), *, piano_adaptation=False):
    by_tick = defaultdict(list)
    for n in notes:
        if n.get('articulation_origin') != 'left_hand_legato':
            by_tick[n['start_tick']].append(n)
    ticks = sorted(by_tick.keys() | set(other_ticks))
    actions = []
    for i, t in enumerate(ticks):
        if t not in by_tick:
            continue
        group = sorted(by_tick[t], key=lambda n: -n['string'])
        first = group[0]
        stop = min(n['picking_stop_tick'] for n in group)
        stop = min(stop, ticks[i+1] if i+1 < len(ticks) else stop)
        span = stop - t
        strings = [n['string'] for n in group]
        token = ''.join(map(str, strings))
        pattern, kind, prefix = ('PIANO_TO_GUITAR', 'piano_to_guitar', 'piano_to_guitar') if piano_adaptation else (
            'SOURCE_PICKING', 'source_picking', 'source_pick')
        refs = [n['piano_to_guitar_ref'] if piano_adaptation else source_ref(n) for n in group]
        event = dict(id=f'{prefix}_{t}', start_tick=t, pattern_id=pattern,
                     realization_kind=kind, measure=first['picking_measure'], action_span_ticks=span,
                     strings=strings, note_ids=[n['id'] for n in group], chord_id=first['chord_id'],
                     direction=None, token=token, kind='pinch' if len(strings) > 1 else 'pluck', dynamic='mp',
                     strong=t % 480 == 0, evidence_refs=refs,
                     picking_grid=first['picking_grid'])
        if piano_adaptation:
            event.update(arrangement_origin=kind, strong=any(n.get('source_accent') for n in group),
                         source_onset_us=min(n['source_onset_us'] for n in group))
        elif first.get('arrangement_origin') == kind:
            event['arrangement_origin'] = kind
        if any(n.get('verified_lead') for n in group):
            event['verified_lead'] = True
        actions.append(event)
        for n in group:
            n.update(default_action_id=event['id'], right_hand_token=token, right_hand_duration_source=SOURCE,
                     right_hand_duration_ticks=span)
    return actions


def _action_cuts(guitar, attacks):
    cuts = {e['start_tick'] for e in attacks}
    cuts.update(e['start_tick'] for e in guitar.get('selected_pattern_actions', ()))
    cuts.update(r['start_tick'] for r in guitar.get('notation_regions', ()) if r.get('reason') == 'explicit_selection')
    return cuts


def rebuild_picking_actions(guitar):
    """Rebuild both right-hand tables after the technique planner accepts or rejects a link."""
    notes = [n for n in guitar['notes'] if is_source_note(n)]
    ids = {n['id'] for n in notes}
    for n in notes:
        for k in ('default_action_id', 'right_hand_token', 'right_hand_duration_source', 'right_hand_duration_ticks'):
            n.pop(k, None)
    defaults = [e for e in guitar['default_pattern_actions'] if e.get('realization_kind') != 'source_picking']
    attacks = []
    for e in guitar.get('attack_events', ()):
        kept = [i for i in e['note_ids'] if i not in ids]
        if kept:
            row = e if kept == e['note_ids'] else dict(e, note_ids=kept,
                                                     kind='pinch' if len(kept) > 1 else 'pluck')
            if row is not e and 'strings' in e:
                row['strings'] = [s for note_id, s in zip(e['note_ids'], e['strings']) if note_id in kept]
            attacks.append(row)
    actions = _right_hand_actions(notes, _action_cuts(guitar, attacks))
    attacks.extend(dict(e, source=SOURCE, stroke=None, right_hand_duration_source=SOURCE,
                        right_hand_duration_ticks=e['action_span_ticks']) for e in actions)
    guitar['default_pattern_actions'] = sorted([*defaults, *actions], key=lambda e: e['start_tick'])
    guitar['attack_events'] = sorted(attacks, key=lambda e: e['start_tick'])
    refresh_picking_ranges(guitar)


def _play(project, plan, spans, *, gate=None, protection=(), lead_voice=(), fixed=()):
    if not spans:
        return [], []
    from instrumental_arrangement_v2 import _merge

    spans = _merge(spans)
    starts = [a for a, _ in spans]
    snapshot = project[KEY]
    shared = snapshot['plan']
    guitar = project['arrangements']['guitar']
    clock = SongClock(project['accepted_vocal_project'])
    if gate is None:
        gate = dict(timeline_v38=shared['gate'], terminal_start_us=shared['terminal_start_us'],
                    quiet_us=snapshot['observations'].get('quiet_us', ()))
        protection, _ = hard_protection(project)

    def in_span(t):
        i = bisect_right(starts, t) - 1
        return i >= 0 and t < spans[i][1]

    rows, out_of_range = [], []
    for r in _sources(snapshot, guitar, gate, clock, protection, (), lead_voice):
        t = r['start_tick']
        if not in_span(t):
            continue
        capo = capo_at(guitar, t)
        if not 40+capo <= r['pitch'] <= 76+capo:
            out_of_range.append(dict(id=r['id'], pitch=r['pitch'], measure=r['measure'], capo=capo))
            continue
        stop = min(r['stop_tick'], spans[bisect_right(starts, t)-1][1])
        if stop-t >= r['picking_grid']:
            rows.append(dict(r, stop_tick=stop, end_tick=min(stop, r['end_tick'])))
    measures = {r['id']: r['measure'] for r in rows}
    # The printed TAB places both ends of a technique in a single measure's coordinates.
    candidates = {(r['from_ref'], r['to_ref']): r for r in shared['legato_candidates'] if r['kind'] in TECHNIQUES
                  and measures.get(r['from_ref']) == measures.get(r['to_ref']) == r['measure']}
    endpoints = {ref for pair in candidates for ref in pair}
    groups = list(_groups(project, rows, endpoints))
    retained = [n for n in fixed if not in_span(n['start_tick'])]
    legacy = snapshot.get('acoustic_v311', {}).get('version') == LEGACY_FEATURE_VERSION
    paths = solve_phrase_v27(groups, clock, guitar.get('configuration'),
                             legato_links=candidates, fixed=retained, legacy=legacy)
    notes = _write_notes(paths, candidates, legacy=legacy)
    played = {source_ref(n) for n in notes}
    music = [dict(measure=r['measure'], start_tick=r['start_tick'], evidence_refs=[r['id']], reason='unplayable')
             for r in rows if r['id'] not in played]
    spacing = []
    if legacy:
        fixed_ticks = {n['start_tick'] for n in guitar['notes'] if not in_span(n['start_tick'])}
        if '_bound_picking_spacing' in project:
            notes, spacing = _replay_legacy_picking_spacing(notes, project, fixed_ticks)
        else:
            notes, spacing = _fit_legacy_spacing(notes, rows, project, fixed_ticks)
    for key, decisions in (('music_omissions', music), ('picking_spacing_omissions', spacing)):
        plan[key] = sorted([*(r for r in plan.get(key, ()) if not in_span(r['start_tick'])), *decisions],
                           key=lambda r: r['start_tick'])
    omitted = {r['id']: r for r in plan.get('out_of_range_picking_events', ()) if r['id'] not in played}
    omitted.update((r['id'], r) for r in out_of_range)
    plan['out_of_range_picking_events'] = [omitted[i] for i in sorted(omitted, key=_sort_ref)]
    return _right_hand_actions(notes), notes


def realize(project, plan, windows, record):
    return shapes.realize(project, plan, windows, record, play=_play, independent_notes=True)


def bridge(project, gate, ir):
    recovered = {r['measure'] for r in project[KEY]['plan']['recovery_events']}
    return previous.bridge(project, gate, ir, play=_play, refresh=refresh_picking_ranges, recovered_measures=recovered)


def refresh_picking_ranges(guitar):
    from instrumental_arrangement_v2 import _merge

    guitar['default_right_hand_plan']['picking_ranges'] = [list(pair) for pair in _merge(
        [(n['start_tick'], n['end_tick']) for n in guitar['notes'] if is_source_note(n)])]


def picking_validator(guitar, snapshot, gate, clock, *, protection=(), fixed_ticks=(), lead_voice=()):
    from accompaniment_policy import uses_v312_plan

    expected = {r['id']: r for r in _sources(snapshot, guitar, gate, clock, protection, fixed_ticks, lead_voice)}
    portable = uses_v312_plan(snapshot.get('version'))
    if portable:
        from default_guitar_song_plan_v28 import source_pitch_matches
        from accompaniment_plan_v312 import local_guitar_picking
        admitted = {b['measure'] for b in snapshot['plan']['bars'] if local_guitar_picking(b)}

    def valid(n):
        r = expected.get(source_ref(n))
        if r is None or portable and r['measure'] not in admitted:
            return False
        t = r['start_tick']
        capo = capo_at(guitar, t)
        stop = n.get('picking_stop_tick')
        timing = (n['start_tick'], n.get('picking_grid')) == (t, r['picking_grid']) and n['end_tick'] <= r['end_tick']
        return (n.get('source_picking_ref') == r['observation_ref']
                and ('source_picking_ref' in n) == (r['observation_ref'] is not None)
                and n.get('source_recovery_ref') == r['recovery_ref']
                and ('source_recovery_ref' in n) == (r['recovery_ref'] is not None)
                and timing and n.get('picking_measure') == r['measure']
                and (source_pitch_matches(n, r['pitch']) if portable else n['pitch_midi'] == r['pitch'])
                and t < n['end_tick'] and type(stop) is int
                and n['end_tick'] <= stop <= r['stop_tick'] and n['fret'] >= 0
                and TUNING.get(n['string'], -128) + n['fret'] + capo == n['pitch_midi']
                and allowed(gate['timeline_v38'], t, r['verified_lead'] and n.get('verified_lead')))

    return valid


def _bound_action(event, notes):
    return (notes and all(n and is_source_note(n) and n.get('default_action_id') == event['id']
                         and n['start_tick'] == event['start_tick'] and n['picking_grid'] == event.get('picking_grid')
                         and n['picking_measure'] == event.get('measure')
                         and n.get('articulation_origin') != 'left_hand_legato' for n in notes)
            and [source_ref(n) for n in notes] == event.get('evidence_refs')
            and event['kind'] == ('pinch' if len(notes) > 1 else 'pluck'))


def verify_picking(guitar, snapshot, gate, clock, *, protection=(), fixed_ticks=(), lead_voice=()):
    for rows in (guitar['default_pattern_actions'], guitar.get('attack_events', ())):
        ids = [e['id'] for e in rows if e.get('id') is not None]
        if len(ids) != len(set(ids)):
            raise ValueError('协议 8 默认动作或起音事件编号重复')
    validate_effective_bindings(guitar)
    valid = picking_validator(guitar, snapshot, gate, clock, protection=protection,
                              fixed_ticks=fixed_ticks, lead_voice=lead_voice)
    notes = {n['id']: n for n in guitar['notes'] if is_source_note(n)}
    if (len({source_ref(n) for n in notes.values()}) != len(notes)
            or any('pending_legato' in n or not valid(n) for n in notes.values())):
        raise ValueError('协议 8 吉他音符与原始观测、恢复记录或最终门控不符')
    bound, ticks = set(), set()
    attacks = {e.get('id'): e for e in guitar.get('attack_events', ()) if e.get('realization_kind') == 'source_picking'}
    other_ticks = _action_cuts(guitar, (e for e in guitar.get('attack_events', ())
                                        if e.get('realization_kind') != 'source_picking'))
    expected_spans = {e['start_tick']: e['action_span_ticks']
                      for e in _right_hand_actions([dict(n) for n in notes.values()], other_ticks)}
    for e in guitar['default_pattern_actions']:
        if e.get('realization_kind') != 'source_picking':
            continue
        a = attacks.pop(e['id'], {})
        group = [notes.get(i) for i in e['note_ids']]
        if (e['start_tick'] in ticks or not _bound_action(e, group)
                or not 15 <= e['action_span_ticks'] == expected_spans.get(e['start_tick'])
                or any(n.get('right_hand_duration_ticks') != e['action_span_ticks'] for n in group)
                or any(a.get(k) != e[k] for k in e) or a.get('right_hand_duration_ticks') != e['action_span_ticks']):
            raise ValueError('协议 8 默认拨弦与起音事件或来源绑定不符')
        bound.update(e['note_ids'])
        ticks.add(e['start_tick'])
    edges = {r['id']: r for r in snapshot['plan']['legato_candidates'] if r['kind'] in TECHNIQUES}
    legacy = snapshot.get('acoustic_v311', {}).get('version') == LEGACY_FEATURE_VERSION
    techniques = effective_techniques(guitar)
    checked = set()
    for t in techniques:
        if t['to_note_id'] not in notes:
            continue
        a, b = notes.get(t['from_note_id']), notes[t['to_note_id']]
        r = edges.get(t.get('source_legato_ref'))
        if (not a or not r or (r['from_ref'], r['to_ref']) != (source_ref(a), source_ref(b))
                or not a['picking_measure'] == b['picking_measure'] == r['measure']
                or t.get('measure') != r['measure']
                or t.get('right_hand_reattack') is not False or b.get('articulation_origin') != 'left_hand_legato'
                or b.get('articulation_ref') != t['id']
                or t['kind'] not in legato_kinds_for_edge(r, a['fret'], b['fret'], legacy=legacy)):
            raise ValueError('协议 8 左手目标缺少有效的声学技巧绑定')
        checked.update((a['id'], b['id']))
        bound.add(b['id'])
    if checked:
        from guitar_finger_continuity import validate_finger_continuity
        if not validate_finger_continuity(guitar, clock.project, techniques=techniques, scopes=checked)['valid']:
            raise ValueError('协议 8 左手技巧与实际连续指法不符')
    if bound != notes.keys() or attacks:
        raise ValueError('协议 8 发声音符缺少对应拨弦或左手技巧')


def fine_picking_ticks(guitar):
    notes = {n['id']: n for n in guitar['notes'] if is_source_note(n)}
    ticks = {e['start_tick'] for e in guitar.get('default_pattern_actions', ())
             if e.get('realization_kind') == 'source_picking' and e.get('picking_grid') == FINE_GRID
             and _bound_action(e, [notes.get(i) for i in e['note_ids']])}
    attacked = {i for key in ('attack_events', 'default_pattern_actions', 'selected_pattern_actions')
                for e in guitar.get(key, ()) for i in e.get('note_ids', ())}
    for t in effective_techniques(guitar):
        a, b = notes.get(t['from_note_id']), notes.get(t['to_note_id'])
        if (a and b and b.get('picking_grid') == FINE_GRID and t.get('right_hand_reattack') is False
                and b['id'] not in attacked and b.get('articulation_origin') == 'left_hand_legato'
                and b.get('articulation_ref') == t.get('id')
                and t.get('source_legato_ref') == f'legato_{source_ref(a)}_{source_ref(b)}'):
            ticks.add(b['start_tick'])
    return ticks
