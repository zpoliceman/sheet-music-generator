"""Versioned immutable-source logical phrases and independent octave domains.

The domain pass is an optimistic necessary check. It preserves every logical
phrase's fixed octave and delegates actual held strings/fingers to solve_path.
"""
from copy import deepcopy
from functools import lru_cache
from pathlib import Path

VERSION = 1


def source_phrases(shared, arrangement, editable):
    from score_export import read_json, sha256
    from guitar_instrumental_register import melodic_phrases, editable_notes, fingerprint
    info = arrangement.get('guitar_voice_plan', {})
    path = Path(info.get('source_path', ''))
    if (arrangement.get('configuration', {}).get('instrumental_source_phrase_version') != VERSION
            or info.get('source_phrase_version') != VERSION or not path.is_file()
            or sha256(path) != info.get('source_sha256')):
        raise ValueError('新逻辑乐句缺少不可变原始来源或版本绑定。')
    snapshot = read_json(path)
    if (snapshot['recipe'].get('source_phrase_version', 0) != VERSION
            or snapshot['arrangement']['configuration'].get('instrumental_source_phrase_version') != VERSION
            or snapshot['shared']['input_binding'] != shared['input_binding']):
        raise ValueError('逻辑乐句的来源配方、音轨绑定或策略版本不一致。')
    raw = snapshot['arrangement']
    original_phrases = melodic_phrases(snapshot['shared'], raw['notes'], editable_notes(snapshot['shared'], raw))
    phrase_by_claim = {identity: phrase['id'] for phrase in original_phrases for identity in phrase['note_ids']}
    original = {note['id']: note for note in raw['notes']}
    parent = {phrase['id']: phrase['id'] for phrase in original_phrases}
    def find(identity):
        while parent[identity] != identity:
            parent[identity] = parent[parent[identity]]
            identity = parent[identity]
        return identity
    selected = [note for note in arrangement['notes'] if note['id'] in editable and note['role'] == 'instrumental_melody']
    claims_by_note = {}
    # A shared realization may connect source phrases. Such phrases become one
    # coherent octave group, rather than allowing one held/replucked voice to split.
    for note in selected:
        claims = note.get('voice_source_claim_ids') or [note['id']]
        if not claims or any(identity not in phrase_by_claim for identity in claims):
            raise ValueError('器乐实现缺少可核对的原始主线乐句。')
        if any(original[identity].get('source_request_pitch_midi') is None for identity in claims):
            raise ValueError('逻辑乐句不能把自动伴随伪装成原始主线。')
        origins = sorted({phrase_by_claim[identity] for identity in claims})
        first = find(origins[0])
        for identity in origins[1:]:
            parent[find(identity)] = first
        claims_by_note[note['id']] = list(claims)
    grouped = {}
    for note in selected:
        key = find(phrase_by_claim[claims_by_note[note['id']][0]])
        grouped.setdefault(key, []).append(note)
    results, provenance = [], []
    for _, notes in sorted(grouped.items(), key=lambda item: (min(note['start_tick'] for note in item[1]), item[0])):
        notes = sorted(notes, key=lambda note: (note['start_tick'], note['id']))
        claims = sorted({identity for note in notes for identity in claims_by_note[note['id']]})
        origins = sorted({phrase_by_claim[identity] for identity in claims})
        sections = {note['section'] for note in notes}
        if len(sections) != 1:
            raise ValueError('同一源持续实现跨越不兼容的器乐段类别。')
        start, pitch = min(note['start_tick'] for note in notes), notes[0]['pitch_midi']
        phrase = {'id': 'instrumental_phrase_' + str(len(results) + 1).zfill(4),
                  'section': next(iter(sections)), 'start_tick': start,
                  'end_tick': max(note['end_tick'] for note in notes),
                  'note_ids': [note['id'] for note in notes],
                  'signature': tuple((note['start_tick'] - start, note['end_tick'] - note['start_tick'],
                                      note['pitch_midi'] - pitch) for note in notes),
                  'source_logical_phrase_ids': origins, 'source_claim_ids': claims}
        results.append(phrase)
        provenance.append({'phrase_id': phrase['id'], 'source_logical_phrase_ids': origins,
                           'source_claim_ids': claims, 'realization_note_ids': phrase['note_ids'],
                           'source_intervals': [{'id': identity, 'start_tick': original[identity]['start_tick'],
                                                  'end_tick': original[identity]['end_tick'],
                                                  'pitch_midi': original[identity]['pitch_midi']} for identity in claims]})
    return results, {'version': VERSION, 'source_path': str(path.resolve()), 'source_sha256': info['source_sha256'],
                     'source_notes_sha256': fingerprint(raw['notes']), 'groups': provenance,
                     'source_boundaries_precede_automatic_rearticulation': True,
                     'all_real_attacks_and_releases_preserved': True, 'individual_note_octave_folding': False}


def plan_source_phrases(shared, arrangement, editable, octave_candidates):
    from guitar_capo import capo_at
    from guitar_instrumental_register import locations, role_order_valid, grip_info
    groups, provenance = source_phrases(shared, arrangement, editable)
    notes = arrangement['notes']
    original = {note['id']: note for note in notes}
    membership = {identity: group['id'] for group in groups for identity in group['note_ids']}
    shifts = tuple(octave_candidates)
    if not shifts or any(type(shift) is not int or shift > 0 or shift % 12 for shift in shifts):
        raise ValueError('逻辑乐句必须使用完整非正八度候选；冻结初选仅可使用零移位。')
    events = sorted({tick for note in notes for tick in (note['start_tick'], note['end_tick'])})
    voicing = arrangement['configuration'].get('instrumental_register_voicing_version', 1)
    active_at = {tick: [note for note in notes if note['start_tick'] <= tick < note['end_tick']] for tick in events}
    group_ticks = {group['id']: [tick for tick in events if any(
        original[identity]['start_tick'] <= tick < original[identity]['end_tick'] for identity in group['note_ids'])]
        for group in groups}
    domains = {}
    for group in groups:
        domains[group['id']] = tuple(shift for shift in shifts if all(
            locations(note, capo_at(arrangement, tick), shift, 12, editable, voicing)
            for tick in group_ticks[group['id']] for note in active_at[tick]
            if membership.get(note['id']) == group['id']))
    # 如果单弹主旋律就超出音域，先报告该句，避免在邻近声部反复试删伴奏。
    check_order = sorted(groups, key=lambda group: bool(domains[group['id']]))
    cache = {}
    def possible(tick, fixed_group, fixed_shift):
        capo = capo_at(arrangement, tick)
        key = (tuple(note['id'] for note in active_at[tick]), capo, fixed_group, fixed_shift,
               tuple(sorted(domains.items())))
        if key in cache:
            return cache[key]
        options = []
        for note in active_at[tick]:
            logical = membership.get(note['id'])
            candidates = ((fixed_shift,) if logical == fixed_group else domains[logical]) if logical else (0,)
            choices = [(position, shift) for shift in candidates
                       for position in locations(note, capo, shift, 12, editable, voicing)]
            if not choices:
                cache[key] = False
                return False
            options.append((note, logical, choices))
        options.sort(key=lambda item: (len(item[2]), item[0]['id']))
        def visit(index, chosen, known):
            if index == len(options):
                return True
            note, logical, choices = options[index]
            used = {position[0] for position in chosen.values()}
            for position, shift in choices:
                if position[0] in used or logical in known and known[logical] != shift:
                    continue
                combined = {**chosen, note['id']: position}
                if not role_order_valid(combined, original) or grip_info({value[0]: value[1] for value in combined.values()}) is None:
                    continue
                if visit(index + 1, combined, {**known, logical: shift} if logical else known):
                    return True
            return False
        cache[key] = visit(0, {}, {fixed_group: fixed_shift})
        return cache[key]
    # Sound, finite arc pruning: other logical groups may choose independent
    # octaves at this necessary-check stage. The held-string solver later makes
    # one coherent choice per group across its entire true sounding interval.
    changed = True
    while changed:
        changed = False
        for group in check_order:
            identity = group['id']
            retained = tuple(shift for shift in domains[identity]
                             if all(possible(tick, identity, shift) for tick in group_ticks[identity]))
            if not retained:
                error = ValueError('器乐十二品内未找到可行路径：原始逻辑乐句没有完整固定八度域；' +
                                   str({'phrase': identity, 'source_phrases': group['source_logical_phrase_ids'],
                                        'previous_domain': domains[identity]}))
                ticks = group_ticks[identity]
                if domains[identity]:
                    blocked = {next(t for t in ticks if not possible(t, identity, shift))
                               for shift in domains[identity]}
                else:
                    # 主旋律单独弹也放不下，删伴奏不会改变这个结论。
                    error.melody_range_conflict = True
                    blocked = {next(t for t in ticks if any(
                        not locations(n, capo_at(arrangement,t), shift, 12, editable, voicing)
                        for n in active_at[t] if membership.get(n['id']) == identity)) for shift in shifts}
                error.register_conflict_ticks = sorted(blocked)
                error.register_failure_tick = max(blocked)
                raise error
            if retained != domains[identity]:
                domains[identity] = retained
                changed = True
    for group in groups:
        group['octave_candidates'] = list(domains[group['id']])
    return groups, {'version': 3, 'source_phrase_policy_version': VERSION,
                    'maximum_fret': 12, 'source_phrase_count': len(groups), 'result_phrase_count': len(groups),
                    'additional_boundaries': [], 'source_provenance': provenance,
                    'source_note_octave_domains': {identity: list(domains[group['id']]) for group in groups for identity in group['note_ids']},
                    'independent_logical_phrase_octaves': True, 'instantaneous_check_is_necessary_not_sufficient': True,
                    'final_sustained_string_search_required': True, 'never_split_held_melody': True,
                    'never_fold_individual_notes': True}
