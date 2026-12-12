"""Choose legato transitions on the solved instrumental melody without refingering."""
from collections import Counter
from operator import itemgetter

from accompaniment_analysis import SongClock
from guitar_capo import capo_at
from guitar_finger_continuity import _locked, can_apply_technique, validate_finger_continuity
from guitar_variable_repeat import measure_timeline

VERSION = 1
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
