"""独立核对稳定唱段实际发声的性质音，左手图里的未拨弦不算已发声。"""
from copy import deepcopy

from guitar_readable_arrangement import guitar_shared_view,measure_timeline
from accompaniment_analysis import SongClock
from guitar_rhythm_beams import beat_ticks

POLICY={'version':1,'scope':'actual_stable_vocal_harmony_windows',
    'perfect_fifth_optional':True,'source_bass_required':True,
    'diagram_only_tones_do_not_count':True,'minimum_overlap_ticks':120}
ACTUAL_RIGHT_HAND = {**POLICY, 'version': 2, 'scope': 'actual_default_right_hand_harmony_windows'}
KEY = 'guitar_harmony_coverage'


def bind_coverage(project):
    report = assess(project)
    project[KEY] = report
    project['arrangements']['guitar'][KEY] = deepcopy(report)


def require_coverage(project):
    rebuilt = assess(project)
    if project.get(KEY) != rebuilt or project['arrangements']['guitar'].get(KEY) != rebuilt:
        raise ValueError('协议 9 和声覆盖报告与实际演奏复算不符')

def assess(project):
    guitar=project['arrangements']['guitar'];notes=guitar['notes'];voice=project['accepted_vocal_project']
    from accompaniment_policy import KEY as policy_key, uses_v312_plan

    version = project.get('instrumental_arrangement_v2', {}).get(policy_key)
    if uses_v312_plan(version if version is not None else guitar.get('default_right_hand_policy_version',
                                                                  guitar.get('default_right_hand_plan', {}).get('policy_version'))):
        return _assess_right_hand(project, guitar, notes, voice)
    clock=SongClock(voice);timeline=measure_timeline(voice);checked=[];unassessed=[]
    for chord in guitar_shared_view(project)['harmony']:
        a,b=chord['start_tick'],chord['end_tick']
        selected=[n for n in notes if n['start_tick']<b and n['end_tick']>a]
        if not any(n.get('stable_vocal_pattern_id') and a<=n['start_tick']<b for n in selected):
            unassessed.append({'chord_id':chord['id'],'reason':'outside_new_stable_vocal_scope'});continue
        required=(set(chord['pitch_classes'])-{(chord['root_pc']+7)%12})|{chord['bass_pc']}
        played={n['pitch_midi']%12 for n in selected if min(b,n['end_tick'])-max(a,n['start_tick'])>=min(120,b-a)}
        bars=[m['number'] for m in timeline if m['start_tick']<b and m['end_tick']>a]
        checked.append({'chord_id':chord['id'],'name':chord['name'],'start_tick':a,'end_tick':b,
            'start_seconds':clock.seconds(a),'end_seconds':clock.seconds(b),'measures':bars,
            'required_pitch_classes':sorted(required),'actual_pitch_classes':sorted(played),
            'missing_pitch_classes':sorted(required-played),'passed':required<=played,
            'actual_note_ids':[n['id'] for n in selected]})
    missing=[r for r in checked if not r['passed']]
    result = {'policy':POLICY,'passed':bool(checked) and not missing,'checked_windows':len(checked),
        'missing_windows':len(missing),'windows':checked,'outside_scope':unassessed,
        'musical_accuracy_verified':False,'other_requirements_verified':False}
    if guitar.get('applied_picking_reviews'):
        from reviewed_guitar_picking import verified_reviews
        by_id = {r['chord_id']:r for r in checked}
        for review in verified_reviews(project):
            row = by_id[review['chord_id']]
            row['heard_choice'] = review['choice']
            pc = review['extra']['pitch_midi'] % 12
            if review['choice'] in ('A','same','either') and pc in row['missing_pitch_classes']:
                row['accepted_omissions'] = [pc]
        result['unresolved_windows'] = sum(bool(set(row['missing_pitch_classes'])-set(row.get('accepted_omissions',[]))) for row in missing)
    return result

def _bass_identity(chord):
    root = chord.get('root_pc')
    return root, chord.get('bass_pc', root)


def _chord_identity(chord):
    root, bass = _bass_identity(chord)
    quality = chord.get('quality') or ''
    quality = {'maj': '', 'min': 'm'}.get(quality, quality)
    pitches = set(chord.get('pitch_classes', ()))
    if root is not None and (quality in ('', 'm') or 'sus' in quality):
        pitches.discard((root + 7) % 12)
    return root, bass, quality, frozenset(pitches)


def _explicit_third_omission(chord, thirds):
    quality = chord.get('quality') or ''
    omitted = set(chord.get('omitted_pitch_classes', ())) & thirds
    if ('sus' in quality or quality in ('5', 'omit3', 'no3')) and not thirds.intersection(chord.get('pitch_classes', ())):
        omitted |= thirds
    return omitted


def _early_change(chord, following, source, timeline):
    boundary = following['start_tick']
    bar = next((b for b in timeline if b['start_tick'] <= boundary - 1 < b['end_tick']), None)
    written = _chord_identity(following)
    if bar is None or boundary != chord['end_tick'] or written[0] is None or _chord_identity(chord) == written:
        return boundary
    # A measured suspension can legitimately replace the third in the guitar
    # grip. Its characteristic tone must also be present at the nominal change.
    identities = {written}
    thirds = {(written[0] + 3) % 12, (written[0] + 4) % 12}
    for r in source:
        if r['start_tick'] <= boundary < r['end_tick'] and _bass_identity(r) == written[:2]:
            omitted = _explicit_third_omission(r, thirds)
            if omitted and written[3] - omitted <= set(r.get('pitch_classes', ())):
                identities.add(_chord_identity(r))
    earliest = max(chord['start_tick'] + 1, boundary - beat_ticks(bar['meter']))
    return min((r['start_tick'] for r in source if earliest <= r['start_tick'] < boundary <= r['end_tick']
                and _chord_identity(r) in identities), default=boundary)


def _required_tones(chord, recorded, a, z):
    root, bass = _bass_identity(chord)
    pitches = set(chord['pitch_classes'])
    quality = chord.get('quality') or ''
    if quality in ('', 'maj', 'm', 'min') or 'sus' in quality:
        pitches.discard((root + 7) % 12)
    thirds = {(root + 3) % 12, (root + 4) % 12}
    source_roles = [r for r in recorded if r.get('root_pc') == root
                    and r['start_tick'] <= a and z <= r['end_tick']]
    omitted = set()
    for evidence in source_roles:
        source_quality = evidence.get('quality') or ''
        source_pitches = set(evidence.get('pitch_classes', ()))
        evidence_omits = _explicit_third_omission(evidence, thirds)
        omitted.update(evidence_omits)
        if evidence_omits and 'sus' in source_quality:
            degree = (root + (2 if 'sus2' in source_quality else 5)) % 12
            if degree in source_pitches:
                pitches.add(degree)
    return (pitches - omitted) | {root, bass}, sorted(omitted & pitches)


def _sounding_bass(notes, a, z, minimum):
    cuts = sorted({a, z} | {n[k] for n in notes for k in ('start_tick', 'end_tick') if a < n[k] < z})
    intervals = {}
    for left, right in zip(cuts, cuts[1:]):
        low = min((n['pitch_midi'] for n in notes if n['start_tick'] <= left < n['end_tick']), default=None)
        if low is not None:
            intervals[low % 12] = intervals.get(low % 12, 0) + right - left
    return sorted(pc for pc, duration in intervals.items() if duration >= minimum)


def _assess_right_hand(project, guitar, notes, voice):
    from guitar_performance_actions import effective_actions, effective_techniques
    from instrumental_arrangement_v2 import _merge

    clock = SongClock(voice)
    timeline = measure_timeline(voice)
    shared = project['shared_analysis']
    recorded = shared.get('harmony', ())
    chords = guitar.get('readable_harmony', recorded)
    ranges = [(a, z) for b in guitar.get('default_right_hand_plan', {}).get('bar_assignments', ())
              for a, z in b.get('ranges', ())]
    effective = effective_actions(guitar)
    actions = {i for e in effective for i in e.get('note_ids', ())}
    actions.update(t['to_note_id'] for t in effective_techniques(guitar)
                   if not t.get('right_hand_reattack') and t['from_note_id'] in actions)
    ranges.extend((e['start_tick'], e['start_tick'] + e['action_span_ticks'])
                  for e in guitar.get('selected_pattern_actions', ()))
    if not ranges:
        ranges = [(n['start_tick'], n['end_tick']) for n in notes if n['id'] in actions and n.get('section') == 'vocal']
    scope = _merge(ranges)
    sounds = [n for n in notes if n['id'] in actions]
    gate = project.get('instrumental_arrangement_v2', {}).get('replay', {}).get('evidence', {}).get('gate', {})
    timeline_gate = gate.get('timeline_v38')
    if timeline_gate is not None:
        scope = _merge((max(a, w['start_tick']), min(z, w['end_tick'])) for a, z in scope for w in timeline_gate
                       if w['state'] == 'active' and w['start_tick'] < z and a < w['end_tick'])
    starts = {b['id']: _early_change(a, b, recorded, timeline) for a, b in zip(chords, chords[1:])}
    checked, outside = [], []
    for i, chord in enumerate(chords):
        a = starts.get(chord['id'], chord['start_tick'])
        following = chords[i+1] if i+1 < len(chords) else None
        z = starts[following['id']] if following and following['start_tick'] == chord['end_tick'] else chord['end_tick']
        windows = [(max(a, start), min(z, end)) for start, end in scope if start < z and a < end]
        if chord.get('root_pc') is None or not windows:
            outside.append(dict(chord_id=chord['id'], reason='outside_default_right_hand_scope'))
            continue
        for left, right in windows:
            cuts = sorted({left, right} | {r[k] for r in recorded for k in ('start_tick', 'end_tick') if left < r[k] < right})
            pieces = []
            for start, end in zip(cuts, cuts[1:]):
                requirement = _required_tones(chord, recorded, start, end)
                if pieces and pieces[-1][2] == requirement:
                    pieces[-1] = (pieces[-1][0], end, requirement)
                else:
                    pieces.append((start, end, requirement))
            for start, end, (required, omitted) in pieces:
                selected = [n for n in sounds if n['start_tick'] < end and start < n['end_tick']]
                if not selected:
                    continue
                minimum = min(POLICY['minimum_overlap_ticks'], end - start)
                # Held sounds continue across chord boundaries. Include a simultaneous
                # independent lead when deciding which voice is the actual bass.
                sounding = [n for n in notes if n['start_tick'] < end and start < n['end_tick']]
                played = {n['pitch_midi'] % 12 for n in sounding
                          if min(end, n['end_tick']) - max(start, n['start_tick']) >= minimum}
                bass_pcs = _sounding_bass(sounding, start, end, minimum)
                bass = _bass_identity(chord)[1]
                missing = (required - played) | ({bass} if bass not in bass_pcs else set())
                checked.append(dict(chord_id=chord['id'], name=chord['name'], start_tick=start, end_tick=end,
                                    written_start_tick=chord['start_tick'], written_end_tick=chord['end_tick'],
                                    start_seconds=clock.seconds(start), end_seconds=clock.seconds(end),
                                    measures=[b['number'] for b in timeline if b['start_tick'] < end and start < b['end_tick']],
                                    source_omitted_thirds=omitted, required_pitch_classes=sorted(required),
                                    actual_pitch_classes=sorted(played), actual_bass_pitch_classes=bass_pcs,
                                    required_bass_pc=bass, bass_passed=bass in bass_pcs,
                                    missing_pitch_classes=sorted(missing), passed=not missing,
                                    actual_note_ids=[n['id'] for n in sounding]))
    missing = sum(not r['passed'] for r in checked)
    return dict(policy=ACTUAL_RIGHT_HAND, passed=bool(checked) and not missing, checked_windows=len(checked),
                missing_windows=missing, windows=checked, outside_scope=outside,
                musical_accuracy_verified=False, other_requirements_verified=False)


def notice(project):
    from beat_phase_alignment import display_measure
    vocal = project['accepted_vocal_project']
    report=project.get('guitar_harmony_coverage',{})
    missing=[r for r in report.get('windows',[]) if set(r['missing_pitch_classes'])-set(r.get('accepted_omissions',[]))]
    if not missing:return ''
    locations=[]
    for row in missing:
        bars=[display_measure(vocal,n) for n in row['measures']]
        where='第'+'至'.join(dict.fromkeys((bars[0], bars[-1])))+'小节'
        label=where+' '+row['name']
        if label not in locations:locations.append(label)
    accepted = '你已接受的省音另有记录。' if any(w.get('accepted_omissions') for w in report.get('windows',[])) else ''
    return '还有 '+str(len(missing))+' 段缺音待处理，包括'+ '、'.join(locations[:3])+'。'+accepted+'需要你判断的片段列在听审页。'


def source_candidates(project):
    """Compare the written chord with the local alternatives heard in the recording."""
    observations = project['shared_analysis'].get('harmony_windows', [])
    evidence = {}
    for chord in guitar_shared_view(project)['harmony']:
        common = set(chord['pitch_classes']) | {chord['bass_pc']}
        alternatives = set()
        covered_to = chord['start_tick']
        for window in observations:
            if window['end_tick'] <= chord['start_tick'] or window['start_tick'] >= chord['end_tick']:
                continue
            rows = window.get('candidates', [])
            if not rows or window.get('below_harmonic_analysis_energy_floor') or window['start_tick'] > covered_to:
                common.clear()
                break
            best = max(row['score'] for row in rows)
            for row in rows:
                # Same local margin that marks uncertain chords in accompaniment_analysis.
                if best - row['score'] >= .12:
                    continue
                common.intersection_update(row['pitch_classes'])
                if (row['root_pc'], row['quality']) != (chord['root_pc'], chord['quality']):
                    alternatives.add((row['root_pc'], row['quality']))
            covered_to = max(covered_to, window['end_tick'])
        if covered_to < chord['end_tick']:
            common.clear()
        evidence[chord['id']] = {'common_pitch_classes': sorted(common), 'alternatives': sorted(alternatives)}
    return evidence
