"""Realize the sounding harmony with the player's approved grips on a private print copy."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from copy import deepcopy
import hashlib
import json

from accompaniment_analysis import CHORD_TYPES, SongClock, chord_name
from approved_guitar_grips import CONFIG, approved, approved_fingering, chord_key, require_printed
from guitar_capo import capo_at
from guitar_grip_library import fret_map
from guitar_print_guides import chart_library
from guitar_song_form import source_digest
from guitar_variable_repeat import bind_recovered_timeline, recovery_grid
from harmony_v2_planner import plan_song_harmony_v2
from listening_meter_projection import project_score
from listening_score_decisions import apply_decisions
from reviewed_guitar_picking import review_binding, verified_reviews
from score_export import key_definition


VERSION = 'harmony_v2_round3'
COLORS = {'add9': ('sus2', ''), 'sus2': ('add9', ''), 'maj7': ('add9', ''),
          'm7': ('m',), '7': ('7sus4', ''), 'm7b5': ('m7', 'dim7', 'm')}


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _input_digest(project, library_hash, repeat_plan, settings):
    shared = project['shared_analysis']
    guitar = project['arrangements']['guitar']
    config = guitar.get('configuration', guitar)
    return _digest([VERSION, library_hash, settings, project['accepted_vocal_project'],
                    project.get('bar_boundary_revision'), shared.get('harmony_windows'),
                    shared.get('sections'), config.get('capo_segments'), config.get('capo'),
                    config.get('capo_fret'), recovery_grid(project, repeat_plan)])


def grip_candidates(event, capo):
    """Ordered chord keys. The note solver ranks individual voicings within each key."""
    groups = approved()
    root, bass = (event['root_pc']-capo) % 12, (event['bass_pc']-capo) % 12
    q = event['quality']
    base = 'm' if q in ('m', 'm7', 'm7b5') else ''
    keys = [(root, q, bass)]
    if root != bass:
        keys.extend([(root, base, bass), (root, q, root), (root, base, root)])
    colors = COLORS.get(q, (base,))
    if q == 'sus4':
        colors = ('7sus4', '') if event['degree'].startswith('V') else ('',)
    keys.extend((root, color, root) for color in colors)
    if (10, '', 10) in keys and (10, '', 10) not in groups:
        stable, dominant, suspended = (10, 'maj7', 10), (10, '7', 10), (10, 'sus2', 5)
        i = keys.index((10, '', 10))
        keys[i:i+1] = ((dominant, stable, suspended) if event['function'] == 'D'
                       else (stable, suspended, dominant))
    # Additional strings in an approved inversion can save a whole attack.
    # Keep the same quality first, then the corresponding basic triad.
    for quality in dict.fromkeys((q, base)):
        keys.extend(key for key in groups if key[:2] == (root, quality) and key[2] != root)
    return [row for key in dict.fromkeys(keys) for row in groups.get(key, {}).values()]


def _key(tonic, mode):
    names = ('C Db D Eb E F F# G Ab A Bb B' if mode == 'major'
             else 'C C# D Eb E F F# G G# A Bb B').split()
    return key_definition(names[tonic] + ':' + mode)


def _seconds(project, repeat_plan):
    vocal = project['accepted_vocal_project']
    timing = vocal['timing']
    if timing.get('knots'):
        return SongClock(vocal).seconds
    # Lightweight analysis projects may supply only the bar endpoints in seconds.
    bars = (recovery_grid(project, repeat_plan)
            or (project.get('bar_boundary_revision') or {}).get('measure_timeline')
            or timing.get('measure_timeline', []))
    starts = [b['start_tick'] for b in bars]

    def interpolate(tick):
        b = bars[max(0, bisect_right(starts, tick)-1)]
        if 'start_seconds' in b and 'end_seconds' in b:
            fraction = (tick-b['start_tick']) / (b['end_tick']-b['start_tick'])
            return b['start_seconds'] + fraction*(b['end_seconds']-b['start_seconds'])
        return None
    return interpolate


def _write_chords(project, plan, spans, seconds):
    guitar = project['arrangements']['guitar']
    sections = project['shared_analysis'].get('sections', [])
    by_bar = defaultdict(list)
    for span in spans:
        by_bar[span['bar']].append(span)
    measures, harmony, diagrams, charts = [], [], [], {}
    for i, bar in enumerate(plan['measures']):
        measure = {**bar, 'events': []}
        measures.append(measure)
        if not by_bar[i]:
            a, b = bar['start_tick'], bar['end_tick']
            harmony.append(dict(id=f'hv2_rest_{i+1}', start_tick=a, end_tick=b,
                                start_seconds=seconds(a), end_seconds=seconds(b), root_pc=None,
                                quality='', bass_pc=None, identity=[None, '', None], name='N.C.',
                                pitch_classes=[], bass_is_inversion=False, functional_root=None,
                                key=_key(bar['harmonic_tonic_pc'], bar['harmonic_mode'])))
        for j, span in enumerate(by_bar[i], 1):
            row, capo = span['row'], span['capo']
            root, bass = (row['root_pc']+capo) % 12, (row['bass_pc']+capo) % 12
            q = row['quality']
            key = _key(span.get('harmonic_tonic_pc', bar['harmonic_tonic_pc']),
                       span.get('harmonic_mode', bar['harmonic_mode']))
            a, b = span['start_tick'], span['end_tick']
            ident = f'hv2_{i+1}_{j}'
            frets = {str(s): f for s, f in fret_map(row).items()}
            event = dict(at=a-bar['start_tick'], end_at=b-bar['start_tick'], root_pc=root,
                         quality=q, bass_pc=bass, sounding_name=chord_name(root, q, bass, key),
                         shape_name=row['和弦名'], capo=capo, frets=frets, grip_id=row['id'],
                         degree=span['degree'], function=span['function'], chord_id=ident)
            requested = [span['root_pc'], span['quality'], span['bass_pc']]
            if requested != [root, q, bass]:
                event['requested_identity'] = requested
            measure['events'].append(event)
            harmony.append(dict(id=ident, start_tick=a, end_tick=b, start_seconds=seconds(a),
                                end_seconds=seconds(b), root_pc=root, quality=q, bass_pc=bass,
                                identity=[root, q, bass], name=event['sounding_name'], key=key,
                                pitch_classes=sorted({(root+n) % 12 for n in CHORD_TYPES[q]} | {bass}),
                                bass_is_inversion=root!=bass, functional_root=(root-key['tonic_pc'])%12))
            chart = {**approved_fingering(row), **{k:event[k] for k in ('chord_id','root_pc','quality','bass_pc',
                     'sounding_name','shape_name','capo','grip_id')},
                     'frets':dict(frets), 'simplified':False, 'omitted_pitch_classes':[]}
            charts[ident] = chart
            sung = [(max(a, s['start_tick']), min(b, s['end_tick'])) for s in sections
                    if s['kind'] == 'vocal' and a < s['end_tick'] and s['start_tick'] < b]
            for n, (start, end) in enumerate(sung if sections else [(a,b)]):
                diagrams.append(dict(deepcopy(chart), id=f'{ident}_diagram_{n}', section='vocal',
                                     start_tick=start, end_tick=end))
    guitar.update(readable_harmony=harmony, fingering_diagrams=diagrams, approved_guide_changes={})
    return measures, charts


def _update_attack_links(guitar, protected_ids, charts, dropped_ids):
    """Retain the original attack rhythm while pointing live events at the verified notes."""
    harmony = guitar['readable_harmony']
    starts = [h['start_tick'] for h in harmony]
    def at(tick):
        i = bisect_right(starts, tick) - 1
        return harmony[i]['id'] if i >= 0 and tick < harmony[i]['end_tick'] else None

    for note in guitar['notes']:
        if 'chord_id' in note and note.get('id') not in protected_ids:
            note['chord_id'] = at(note['start_tick'])
    events = []
    for event in guitar.get('attack_events', []):
        if dropped_ids.intersection(event.get('note_ids', ())):
            event['note_ids'] = [i for i in event['note_ids'] if i not in dropped_ids]
            if not event['note_ids']:
                continue
        if 'chord_id' in event:
            event['chord_id'] = at(event['start_tick'])
            chart = charts.get(event['chord_id'], {})
            for field in ('shape_name', 'sounding_name'):
                if field in event and field in chart:
                    event[field] = chart[field]
            if 'chart_id' in event:
                diagram = next((d for d in guitar['fingering_diagrams']
                                if d['start_tick'] <= event['start_tick'] < d['end_tick']), None)
                event['chart_id'] = diagram['id'] if diagram else None
        events.append(event)
    if 'attack_events' in guitar:
        guitar['attack_events'] = events


def _printed_frets(grip):
    held = {int(s):f for s,f in grip['frets'].items()}
    return [(s, held.get(s, -1)) for s in range(6, 0, -1)]


def _sync_guides(project, charts):
    guitar = project['arrangements']['guitar']
    guide = chart_library(project)
    starts = {s['start']: s for s in guide['spans']}
    required = set()
    ticks = sorted(n['start_tick'] for n in guitar['notes'])
    for section in project['shared_analysis'].get('sections', []):
        if section['kind'] not in ('intro', 'interlude', 'outro', 'instrumental'):
            continue
        for chord in guitar['readable_harmony']:
            a = max(chord['start_tick'], section['start_tick'])
            b = min(chord['end_tick'], section['end_tick'])
            i = bisect_left(ticks, a)
            if chord['id'] not in charts or i == len(ticks) or ticks[i] >= b:
                continue
            tick = ticks[i]
            required.add((tick, chord['id']))
            chart = charts[chord['id']]
            span = starts.get(tick)
            printed = guide['grips'][span['shape']] if span else None
            if (not printed or printed['name'] != chart['shape_name']
                    or _printed_frets(printed) != _printed_frets(chart)
                    or tuple(printed.get('barre') or ()) != tuple(chart['barre'] or ())):
                guitar['approved_guide_changes'][str(tick)] = chart
    final = chart_library(project)
    if required.difference((s['start'], s['chord']) for s in final['spans']):
        raise ValueError('有器乐段的实际拨弦缺少对应的指法图')
    for span in final['spans']:
        grip = final['grips'][span['shape']]
        expected = charts[span['chord']]
        strings = _printed_frets(grip)
        require_printed(grip['name'], strings, span['start'])
        if grip['name'] != expected['shape_name'] or strings != _printed_frets(expected):
            raise ValueError(f"第 {span['start']} tick 的印刷指法与和声表不一致")


def _capo_metrics(events, candidate):
    exact = open_count = missing_bb = difficulty = 0
    for event in events:
        capo = event['capo'] if candidate is None else candidate
        key = ((event['root_pc']-capo)%12, event['quality'], (event['bass_pc']-capo)%12)
        exact += key in approved()
        desired = event.get('requested_identity', (event['root_pc'],event['quality'],event['bass_pc']))
        missing_bb += ((desired[0]-capo)%12, desired[1], (desired[2]-capo)%12) == (10,'',10)
        choices = grip_candidates(event, capo)
        row = choices[0]
        siblings = approved()[row['root_pc'],row['quality'],row['bass_pc']].values()
        if capo == event['capo']:
            row = next(r for r in siblings if r['id'] == event['grip_id'])
        else:
            row = min(siblings, key=lambda r:(bool(r['横按']), max(r['frets_6_to_1']), r['priority'], r['id']))
        open_count += row['横按'] is None
        difficulty += max(row['frets_6_to_1'])
    n = max(1, len(events))
    return dict(capo=candidate, spans=len(events), exact_count=exact, exact_rate=exact/n,
                open_chord_fraction=open_count/n, missing_bb_count=missing_bb,
                average_fret_difficulty=difficulty/n)


def compute_capo_suggestions(project, harmony=None):
    """Compare actual capo changes with each fixed capo. Difficulty is mean maximum fret."""
    harmony = harmony if harmony is not None else project['harmony_v2']
    guitar = project['arrangements']['guitar']
    events = [(m['start_tick']+e['at'], m['start_tick']+e['end_at'], e)
              for m in harmony['measures'] for e in m['events']]
    segments = harmony['key_segments']
    if not segments:
        return []
    scopes = [('song',segments[0]['start_tick'],segments[-1]['end_tick'])]
    scopes.extend(('key_segment',s['start_tick'],s['end_tick']) for s in segments)
    result = []
    for scope, a, b in scopes:
        selected = [e for start,end,e in events if start < b and a < end]
        actual = list(dict.fromkeys(e['capo'] for e in selected)) or [capo_at(guitar,a)]
        current = actual[0] if len(actual)==1 else actual
        baseline = {**_capo_metrics(selected, None), 'capo': current}
        options = [_capo_metrics(selected, c) for c in range(8)]
        def rank(m):
            return (-m['exact_count'], m['missing_bb_count'], -m['open_chord_fraction'],
                    m['average_fret_difficulty'])
        best = min(options, key=rank)
        keep = rank(baseline) <= rank(best)
        recommended = current if keep else best['capo']
        reason = '当前夹位已是最优选择。' if keep else (
            f"建议夹在第 {recommended} 品，{len(selected)} 个和弦中可精确匹配 {best['exact_count']} 个，"
            f"缺少普通 B♭ 指法的次数由 {baseline['missing_bb_count']} 变为 {best['missing_bb_count']}，"
            f"无需横按的比例由 {baseline['open_chord_fraction']:.0%} 变为 {best['open_chord_fraction']:.0%}，"
            f"各指法最高品位的平均值由 {baseline['average_fret_difficulty']:.1f} 品变为 "
            f"{best['average_fret_difficulty']:.1f} 品。")
        result.append(dict(scope=scope, start_tick=a, end_tick=b, current_capo=current,
                           recommended_capo=recommended, keep_current=keep, reason=reason,
                           current_metrics=baseline, candidates=options))
    return result


def _expire_root_changed_reviews(work, plan, reviews):
    """Expire historical picking reviews whose sounding chord root was changed by harmony_v2."""
    if not reviews:
        return [], []
    superseded = []
    active = []
    for review in reviews:
        rev_root = chord_key(review['sounding_chord'])[0]
        a, b = review['start_tick'], review['end_tick']
        overlapping = [
            e for m in plan['measures'] for e in m['events']
            if m['start_tick'] + e['at'] < b and m['start_tick'] + e['end_at'] > a
        ]
        if overlapping and all(e['root_pc'] != rev_root for e in overlapping):
            superseded.append(dict(
                key=review['key'], old_chord=review['sounding_chord'],
                new_chords=[e['sounding_name'] for e in overlapping],
                start_tick=a, end_tick=b, reason='harmony_v2_root_changed',
            ))
        else:
            active.append(review)
    if not superseded:
        return active, superseded
    expired_keys = {r['key'] for r in superseded}
    guitar = work['arrangements']['guitar']
    remaining_keys = [k for k in guitar.get('applied_picking_reviews', []) if k not in expired_keys]
    if remaining_keys:
        guitar['applied_picking_reviews'] = remaining_keys
    else:
        guitar.pop('applied_picking_reviews', None)
    removed_ids = {n.get('id') for n in guitar.get('notes', [])
                   if n.get('reviewed_pluck_id') in expired_keys}
    if removed_ids:
        guitar['notes'] = [n for n in guitar['notes'] if n.get('id') not in removed_ids]
        for event in guitar.get('attack_events', []):
            if removed_ids.intersection(event.get('note_ids', ())):
                event['note_ids'] = [i for i in event['note_ids'] if i not in removed_ids]
                if event.get('kind') == 'pinch' and len(event['note_ids']) == 1:
                    event['kind'] = 'pluck'
    return active, superseded


def apply_harmony_v2_with_grips(project, *, repeat_plan=None, top_k=3, enable_coupling=True,
                                enable_color=True):
    """Project, plan, and verify privately; publish only after notes and printed charts agree."""
    if project.get('right_hand_selection'):
        return project.get('harmony_v2', False)
    from harmony_v2_playability import protected_indices, resolve_playability
    library = hashlib.sha256(CONFIG.read_bytes()).hexdigest()
    settings = (top_k, enable_coupling, enable_color)
    existing = project.get('harmony_v2') or {}
    if (existing.get('version') == VERSION
            and existing.get('input_digest') == _input_digest(project, library, repeat_plan, settings)
            and existing.get('source_digest') == source_digest(project)):
        return existing
    # A long-lived editor may already have cached a different revision of the JSON file.
    approved.cache_clear()
    work = deepcopy(project)
    if work.get('harmony_v2'):
        work['harmony_v2'].pop('recovered_measure_timeline', None)
    if ('vocal_cleanup_v38' not in work['accepted_vocal_project']
            and work['accepted_vocal_project'].get('inputs', {}).get('mix_audio_sha256')):
        project_score(work)
        apply_decisions(work)
    inputs = _input_digest(work, library, repeat_plan, settings)
    reviews = verified_reviews(work)
    plan = plan_song_harmony_v2(work, repeat_plan=repeat_plan, top_k=top_k,
                                enable_coupling=enable_coupling, enable_color=enable_color)
    active_reviews, superseded_reviews = _expire_root_changed_reviews(work, plan, reviews)
    original_notes = work['arrangements']['guitar'].get('notes', [])
    protected_ids = {original_notes[i].get('id') for i in protected_indices(work)}
    spans, notes, adjustments = resolve_playability(work, plan, grip_candidates)
    guitar = work['arrangements']['guitar']
    guitar['notes'] = notes
    measures, charts = _write_chords(work, plan, spans, _seconds(work, repeat_plan))
    dropped_ids = {a['note_id'] for a in adjustments if a['kind'] == 'drop_redundant_harmony'}
    _update_attack_links(guitar, protected_ids, charts, dropped_ids)
    harmony = dict(version=VERSION, input_digest=inputs, digest=_digest([measures, library]),
                   key_segments=plan['key_segments'], boundaries=plan['boundaries'], measures=measures,
                   playability_adjustments=adjustments)
    if superseded_reviews:
        harmony['superseded_picking_reviews'] = superseded_reviews
    bind_recovered_timeline(work, harmony, repeat_plan)
    work['harmony_v2'] = harmony
    if active_reviews:
        harmony['picking_review_bindings'] = {r['key']:review_binding(r) for r in active_reviews}
        verified_reviews(work)
    else:
        verified_reviews(work)
    _sync_guides(work, charts)
    harmony['capo_suggestions'] = compute_capo_suggestions(work, harmony)
    if _input_digest(work, library, repeat_plan, settings) != inputs:
        raise AssertionError('和声编配改变了投影后的人声、小节、变调夹或声学输入')
    harmony['source_digest'] = source_digest(work)
    form = work.get('guitar_performance_edition')
    if form and form.get('source') != harmony['source_digest']:
        work.pop('guitar_performance_edition')
    for field in ('approved_grip_revision', 'guitar_pop_arrangement'):
        work.pop(field, None)
    for field in ('approved_grip_revision', 'guitar_pop_arrangement', 'guitar_performance_edition'):
        if field not in work:
            project.pop(field, None)
    project.update(work)
    return harmony


apply = apply_harmony_v2_with_grips
