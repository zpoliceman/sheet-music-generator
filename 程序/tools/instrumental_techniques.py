"""Choose legato transitions on the solved instrumental melody without refingering."""
from collections import Counter
from operator import itemgetter

from accompaniment_analysis import SongClock
from guitar_capo import capo_at
from guitar_finger_continuity import _locked, can_apply_technique, validate_finger_continuity
from guitar_variable_repeat import measure_timeline

VERSION = 1
VERSION_V2 = 2
KINDS = {'intro', 'interlude', 'outro', 'instrumental'}


def _protected(project, guitar, report):
    ids = _locked(guitar) | set(report.get('protected_note_ids', ()))
    flags = ('locked_fields', 'reviewed_pluck_id', 'reviewed', 'manual', 'manual_selected',
             'selection_action_id', 'default_action_id', 'review_id', 'listening_review')
    ids.update(n['id'] for n in guitar['notes'] if any(n.get(k) for k in flags))
    spans = list(guitar.get('pure_strum_sections', ())) + list(report.get('pure_strum_sections', ()))
    spans.extend(r for r in guitar.get('notation_regions', ()) if r.get('reason') == 'explicit_selection')
    spans.extend(s for s in project['shared_analysis']['sections'] if s['kind'] not in KINDS)
    spans.extend(n for n in project['accepted_vocal_project'].get('quantized_notes', ())
                 if n.get('lyric_index') is not None)
    for event in guitar.get('selected_pattern_actions', ()):
        ids.update(event.get('note_ids', ()))
        start = event['start_tick']
        spans.append(dict(start_tick=start, end_tick=event.get('end_tick', start+event.get('action_span_ticks', 1))))
    for event in guitar.get('default_pattern_actions', ()):
        ids.update(event.get('note_ids', ()))
    if guitar.get('applied_picking_reviews'):
        from listening_reviews import for_recording
        reviews = for_recording(project['shared_analysis'].get('input_binding', {}))
        spans.extend(r for r in reviews.get('picking_reviews', ()) if r['key'] in guitar['applied_picking_reviews'])
    for n in guitar['notes']:
        if n.get('role') == 'instrumental_melody' and any(
                s['start_tick'] < n['end_tick'] and n['start_tick'] < s['end_tick'] for s in spans):
            ids.add(n['id'])
    return ids


def _benefit(a, b, clock, rise):
    ticks = b['start_tick'] - a['start_tick']
    duration = clock.seconds(b['start_tick']) - clock.seconds(a['start_tick'])
    if not 0 < ticks <= 240 or not 0 < duration <= .32 + 1e-9:
        return None
    if ticks <= 120:
        return '十六分经过音，省去一次快速同弦拨弦'
    if rise is not None and rise <= .55:
        return '目标音起音较弱，保留同弦连贯余音'
    if (abs(a['fret']-b['fret']) <= 2 and duration <= .25 and b['end_tick']-b['start_tick'] <= 240
            and a.get('hand_position') == b.get('hand_position') and (rise is None or rise < .8)):
        return '同把位短装饰音，减少右手交替拨弦'


def plan_instrumental_techniques(project):
    guitar = project['arrangements']['guitar']
    voice = project['accepted_vocal_project']
    report = project.get('instrumental_arrangement_v2', {})
    base = validate_finger_continuity(guitar, voice, techniques=[])
    if not base['valid']:
        raise ValueError(str(base['errors'][:4]))
    accepted = []
    leads = sorted((n for n in guitar['notes'] if n.get('role') == 'instrumental_melody'),
                   key=itemgetter('start_tick'))
    if len(leads) < 2 or not voice.get('timing', {}).get('knots'):
        guitar['instrumental_techniques'] = accepted
        return accepted
    clock = SongClock(voice)
    sections = [s for s in project['shared_analysis']['sections'] if s['kind'] in KINDS]
    bars = measure_timeline(project)
    blocked = _protected(project, guitar, report)
    onsets = Counter(n['start_tick'] for n in guitar['notes'])
    source = report.get('replay', {}).get('evidence', {}).get('melody', {})
    rises = {n['id']: n['attack_rise'] for n in source.get('notes', ()) if 'attack_rise' in n}
    changes = guitar.get('configuration', {}).get('capo_segments', ())
    candidates = []
    for a, b in zip(leads, leads[1:]):
        start, target = a['start_tick'], b['start_tick']
        delta = b['fret'] - a['fret']
        if (a['id'] in blocked or b['id'] in blocked or b.get('melody_accent')
                or a['end_tick'] != target or onsets[target] != 1 or a['string'] != b['string']
                or min(a['fret'], b['fret']) < 0 or not 1 <= abs(delta) <= 3
                or a.get('section_id') != b.get('section_id')
                or any(n.get('section', 'instrumental') not in KINDS for n in (a, b))
                or not any(s['start_tick'] <= start < target < s['end_tick'] for s in sections)
                or capo_at(guitar, start) != capo_at(guitar, target)
                or any(start < row['start_tick'] <= target for row in changes)):
            continue
        bar = next((m for m in bars if m['start_tick'] <= start < target < m['end_tick']), None)
        rise = rises.get(b.get('source_melody_id'), b.get('attack_rise', b.get('onset_strength')))
        reason = _benefit(a, b, clock, rise)
        if not bar or not reason:
            continue
        if a.get('finger') == b.get('finger'):
            kind = 'slide'
        else:
            kind = 'hammer_on' if delta > 0 else 'pull_off'
        if not can_apply_technique(base['timeline'], a, b, kind, clock=clock, max_span=4):
            continue
        event = dict(id=f"legato_{start}_{a['string']}", kind=kind, from_note_id=a['id'], to_note_id=b['id'],
                     string=a['string'], from_fret=a['fret'], to_fret=b['fret'], from_finger=a['finger'],
                     to_finger=b['finger'], start_tick=start, target_tick=target, right_hand_reattack=False,
                     measure=bar['number'], reason=reason)
        candidates.append(event)
    # Every link belongs to one bar, so the two-link bar limit also bounds any chain.
    counts = Counter()
    for event in sorted(candidates, key=lambda t: (t['target_tick']-t['start_tick'], t['start_tick'])):
        if counts[event['measure']] >= 2:
            continue
        trial = sorted([*accepted, event], key=itemgetter('start_tick'))
        if validate_finger_continuity(guitar, voice, techniques=trial)['valid']:
            accepted = trial
            counts[event['measure']] += 1
    guitar['instrumental_techniques'] = accepted
    return accepted


def plan_instrumental_techniques_v2(project):
    from accompaniment_observations_v311 import LEGACY_FEATURE_VERSION
    from accompaniment_policy import locked, uses_v312_plan
    from default_guitar_song_plan_v27 import legato_kinds_for_edge, rebuild_picking_actions, source_ref

    guitar = project['arrangements']['guitar']
    voice = project['accepted_vocal_project']
    report = project.get('instrumental_arrangement_v2', {})
    snapshot = project.get('accompaniment_v38') or report['replay']['evidence']['accompaniment_v38']
    portable = uses_v312_plan(snapshot.get('version'))
    if portable:
        from default_guitar_song_plan_v28 import rebuild_picking_actions
    legacy = snapshot.get('acoustic_v311', {}).get('version') == LEGACY_FEATURE_VERSION
    candidates = {t['id']: t for t in snapshot['plan']['legato_candidates']}
    notes = {n['id']: n for n in guitar['notes']}
    pending = {n['id']: n['pending_legato'] for n in notes.values() if 'pending_legato' in n}
    pending.update((t['to_note_id'], dict(ref=t['source_legato_ref'], from_note_id=t['from_note_id']))
                   for t in guitar.get('instrumental_techniques', ()) if t.get('source_legato_ref'))
    if portable:
        by_ref = {source_ref(n): n for n in notes.values() if source_ref(n) is not None}
        for edge in candidates.values():
            a, b = by_ref.get(edge['from_ref']), by_ref.get(edge['to_ref'])
            if a and b and a['end_tick'] == b['start_tick'] and a['string'] == b['string']:
                pending.setdefault(b['id'], dict(ref=edge['id'], from_note_id=a['id']))
        pending = {i: r for i, r in pending.items() if i in notes and r['from_note_id'] in notes}
    accepted = plan_instrumental_techniques(project)
    counts = Counter(t['measure'] for t in accepted)
    clock = SongClock(voice)
    base = validate_finger_continuity(guitar, voice, techniques=[])
    for ident, proposed in sorted(pending.items(), key=lambda pair: notes[pair[0]]['start_tick']):
        a, b = notes.get(proposed['from_note_id']), notes[ident]
        edge = candidates.get(proposed['ref'])
        if (not a or not edge or (edge['from_ref'], edge['to_ref']) != (source_ref(a), source_ref(b))
                or not a.get('picking_measure') == b.get('picking_measure') == edge['measure']
                or (edge['from_pitch'], edge['to_pitch']) != (a['pitch_midi'], b['pitch_midi'])
                or locked(guitar, a) or locked(guitar, b) or b.get('melody_accent')
                or counts[edge['measure']] >= 4):
            continue
        start, target = a['start_tick'], b['start_tick']
        for kind in legato_kinds_for_edge(edge, a['fret'], b['fret'], legacy=legacy):
            if not can_apply_technique(base['timeline'], a, b, kind, clock=clock):
                continue
            event = dict(id=f"legato_{start}_{a['string']}", kind=kind, from_note_id=a['id'], to_note_id=b['id'],
                         string=a['string'], from_fret=a['fret'], to_fret=b['fret'], from_finger=a['finger'],
                         to_finger=b['finger'], start_tick=start, target_tick=target, right_hand_reattack=False,
                         measure=edge['measure'], source_legato_ref=edge['id'], reason='共享声学证据与连续指法通过核验')
            trial = sorted([*accepted, event], key=itemgetter('start_tick', 'string'))
            if validate_finger_continuity(guitar, voice, techniques=trial)['valid']:
                accepted = trial
                counts[event['measure']] += 1
                break

    removed = set()
    if portable:
        applied = {t[k] for t in accepted if t.get('source_legato_ref') for k in ('from_note_id', 'to_note_id')}
        removed = {n['id'] for n in notes.values() if n.get('requires_source_legato') and n['id'] not in applied}
        plan = guitar['default_right_hand_plan']
        plan.setdefault('music_omissions', []).extend(dict(measure=n['picking_measure'], start_tick=n['start_tick'],
                                                          evidence_refs=[source_ref(n)], arrangement_origin='source_picking',
                                                          reason='unconfirmed_overtone_legato')
                                                     for n in notes.values() if n['id'] in removed)
        guitar['notes'] = [n for n in guitar['notes'] if n['id'] not in removed]
    targets = {t['to_note_id']: t['id'] for t in accepted}
    for n in notes.values():
        n.pop('pending_legato', None)
        if n['id'] in targets:
            n.update(articulation_origin='left_hand_legato', articulation_ref=targets[n['id']])
            for k in ('right_hand_duration_source', 'right_hand_duration_ticks', 'right_hand_token'):
                n.pop(k, None)
        elif n.get('articulation_origin') == 'left_hand_legato':
            del n['articulation_origin']
            n.pop('articulation_ref', None)
    attacks = []
    for e in guitar.get('attack_events', ()):
        ids = [i for i in e['note_ids'] if i not in targets and i not in removed]
        if ids:
            attacks.append(e if ids == e['note_ids'] else dict(e, note_ids=ids, stroke=None,
                           kind='pinch' if len(ids) > 1 else 'pluck'))
    guitar['attack_events'] = attacks
    guitar['instrumental_techniques'] = accepted
    rebuild_picking_actions(guitar)
    return accepted
