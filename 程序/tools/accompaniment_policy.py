"""伴奏版本和吉他、钢琴共用的器乐起音资格。"""
KEY = 'accompaniment_policy_version'
VERSION = '3.3'
CURRENT = '3.12'
VOICE_VERSIONS = {'3.3': '3.2', '3.4': '3.3', '3.5': '3.3', '3.6': '3.3', '3.7': '3.3', '3.8': '3.3', '3.9': '3.3', '3.10': '3.3', '3.11': '3.3', '3.12': '3.3'}
RIGHT_HAND_POLICIES = {'3.3': 'v2.0', '3.4': 'v2.0', '3.5': 'v2.1', '3.6': 'v2.2', '3.7': 'v2.3', '3.8': 'v2.4', '3.9': 'v2.5', '3.10': 'v2.6', '3.11': 'v2.7', '3.12': 'v2.8'}
PURE_STRUM_POLICIES = {'3.3': 1, '3.4': 1, '3.5': 1, '3.6': 2, '3.7': 3, '3.8': 4, '3.9': 4, '3.10': 4, '3.11': 4, '3.12': 4}
PERFORMANCE_PROTOCOLS = {'3.3': 1, '3.4': 1, '3.5': 2, '3.6': 3, '3.7': 4, '3.8': 5, '3.9': 6, '3.10': 7, '3.11': 8, '3.12': 9}
SHARED_PLAN_VERSIONS = {5: 2, 6: 3, 7: 4, 8: 5, 9: 6}
MOTIF_FIELDS = ('motif_id', 'phrase_id', 'motif_role', 'register_tier')


def supported(version):
    if not isinstance(version, str) or version not in VOICE_VERSIONS:
        raise ValueError('未知伴奏策略 ' + str(version))
    return True


def voice_for(version):
    supported(version)
    return VOICE_VERSIONS[version]


def right_hand_for(version):
    supported(version)
    return RIGHT_HAND_POLICIES[version]


def uses_motifs(version):
    return voice_for(version) == '3.3'


def pure_strum_policy_for(version):
    supported(version)
    return PURE_STRUM_POLICIES[version]


def performance_protocol_for(version):
    supported(version)
    return PERFORMANCE_PROTOCOLS[version]


def shared_plan_version_for(protocol):
    return SHARED_PLAN_VERSIONS.get(protocol)


def pure_strum_module(version):
    if type(version) is not int:
        raise ValueError('未知器乐纯扫弦版本')
    if version == 2:
        import instrumental_pure_strum_v2 as module
    elif version == 1:
        import instrumental_pure_strum as module
    elif version == 4:
        import instrumental_pure_strum_v4 as module
    elif version == 3:
        import instrumental_pure_strum_v3 as module
    else:
        raise ValueError('未知器乐纯扫弦版本')
    return module


def vocal_planner(right_hand):
    if uses_v312_plan(right_hand):
        import default_guitar_song_plan_v28 as module
    elif right_hand == 'v2.6':
        import default_guitar_song_plan_v26 as module
    elif right_hand == 'v2.7':
        import default_guitar_song_plan_v27 as module
    elif right_hand == 'v2.5':
        import default_guitar_song_plan_v25 as module
    elif right_hand == 'v2.4':
        import default_guitar_song_plan_v24 as module
    elif right_hand == 'v2.3':
        import default_guitar_song_plan_v23 as module
    elif right_hand == 'v2.2':
        import default_guitar_song_plan_v22 as module
    elif right_hand == 'v2.1':
        import default_guitar_song_plan_v21 as module
    else:
        raise ValueError('未知演唱扫弦版本')
    return module


def uses_transcribed_strum(version):
    return version in ('3.7', 'v2.3') or uses_shared_plan(version)


def uses_shared_plan(version):
    return version in ('3.8', '3.9', '3.10', 'v2.4', 'v2.5', 'v2.6') or uses_v311_plan(version)


def uses_precise_plan(version):
    return version in ('3.9', 'v2.5', 6) or uses_v310_plan(version)


def uses_v310_plan(version):
    return version in ('3.10', 'v2.6', 7) or uses_v311_plan(version)


def uses_v311_plan(version):
    return version in ('3.11', 'v2.7', 8) or uses_v312_plan(version)


def uses_v312_plan(version):
    return version in ('3.12', 'v2.8', 9)


def ordered_total(values):
    """Keep the historical left-to-right accumulation on every Python runtime."""
    total = 0
    for value in values:
        total += value
    return total


def new_recording(project):
    """低层重建还服务于仅有混音的旧工程。已有证据和声部版本由调用方优先分发。"""
    sources = project.get('shared_analysis',{}).get('input_binding',{}).get('sources',{})
    guitar = project.get('arrangements',{}).get('guitar',{})
    return ('other' in sources and 'accompaniment' in sources
            and not guitar.get('instrumental_voice_replay') and not project.get('instrumental_arrangement_v2'))


def uses_continuity(version):
    return version in ('v2.2', '3.6') or uses_transcribed_strum(version)


def uses_vocal_strum(version):
    return is_vocal_right_hand(version) or is_vocal_right_hand(right_hand_for(version))


def is_vocal_right_hand(version):
    return version in ('v2.1', 'v2.2', 'v2.3', 'v2.4', 'v2.5', 'v2.6') or uses_v311_plan(version)


def uses_nc_fragment_trim(version):
    supported(version)
    return version != '3.3'


def has_motifs(binding):
    return enabled(binding) and uses_motifs(binding[KEY])


def verified_motif(note):
    return bool(note.get('motif_id') and note.get('verified_attack') is True
                and note.get('motif_role') in ('primary_attack', 'intra_beat_turn'))


def lead_priority(note):
    if verified_motif(note):
        return 2 if note['motif_role'] == 'primary_attack' else 1
    return 2 if note.get('verified_attack') else 0


def validate_motifs(ir):
    """Bind foreground references to measured events, leaving accompaniment motifs independent."""
    if ir.get('voice_policy_version') != '3.3' or not isinstance(ir.get('motif_voices'), list):
        raise ValueError('声部 3.3 缺少动机记录')
    leads = {n['event_id']:n for n in ir['lead_voice']}
    seen, active_ids = set(), set()
    for group in ir['motif_voices']:
        if not group.get('motif_id') or not group.get('phrase_id') or not group.get('events'):
            raise ValueError('动机或乐句编号缺失')
        for ref in group['events']:
            ident = ref['event_id']
            if (ident in seen or not verified_motif(ref) or not ref.get('register_tier')
                    or any(ref.get(k) != group[k] for k in ('motif_id','phrase_id'))):
                raise ValueError('动机事件重复或来源不符')
            seen.add(ident)
            if ref.get('foreground', ident in leads):
                active_ids.add(ident)
                n = leads.get(ident)
                if (not n or not verified_motif(n) or n['section_id'] != group['section_id']
                        or any(n[k] != ref[k] for k in (*MOTIF_FIELDS,'start_seconds','end_seconds','pitch_midi'))):
                    raise ValueError('动机引用与实际主奏不符')
    if len(leads) != len(ir['lead_voice']) or active_ids != {k for k,n in leads.items() if n.get('motif_id')}:
        raise ValueError('动机主奏来源不完整')
    return active_ids


def motif_pitches(notes, pitches, cost, *, precise=False):
    """Pick one register per motif tier. Repeated source pitches reuse the same choice."""
    from collections import defaultdict
    from itertools import product
    total = ordered_total if precise else sum
    groups = defaultdict(list)
    for n in notes:
        if verified_motif(n):
            groups[n['motif_id']].append(n)
    result = {}
    for group in groups.values():
        tones = defaultdict(set)
        for n in group:
            tones[n['register_tier'], n['motif_role']].add(n['source_pitch_midi'])
        def options(key):
            raw = sorted(tones[key])
            shifts = set.intersection(*({p-s for p in pitches(s)} for s in raw))
            if shifts:
                return [{s:s+shift for s in raw} for shift in sorted(shifts)]
            return [{s:min(pitches(s), key=lambda p:cost(s,p)) for s in raw}]
        def weight(mapping):
            return total(cost(s,p) for s,p in mapping.items())
        anchors = sorted(k for k in tones if k[1] == 'primary_attack')
        def rank(maps):
            by_tier = {k[0]:list(v.values()) for k,v in zip(anchors,maps)}
            spread = (min(by_tier['high']) - max(by_tier['low'])
                      if 'high' in by_tier and 'low' in by_tier else 7)
            return max(0,7-spread), total(map(weight,maps))
        best = min(product(*(options(k) for k in anchors)), key=rank)
        targets = dict(zip(anchors,best))
        for key in tones.keys() - targets.keys():
            primary = targets.get((key[0], 'primary_attack'), {})
            def turn_cost(mapping):
                return weight(mapping) + total(min((abs(p-q) for q in primary.values()), default=0)*.12
                                               for p in mapping.values())
            targets[key] = min(options(key),key=turn_cost)
        for n in group:
            result[id(n)] = targets[n['register_tier'],n['motif_role']][n['source_pitch_midi']]
    return result


def enabled(binding):
    if KEY not in binding:
        return False
    voice_for(binding[KEY])
    return True


def active(ir, pure, gate, sid, t):
    section = next((s for s in ir['sections'] if s['section_id'] == sid
                    and s['start_tick'] <= t < s['end_tick']), None)
    if not section or gate.get('section_activity_v38',{}).get(sid,{}).get(
            'status',section.get('section_status')) != 'analyzed_active':
        return False
    if any(s['section_id'] == sid for s in pure):
        return False
    for key in ('rest_intervals', 'ringout_intervals', 'lead_opened_intervals'):
        if any(r['start_tick'] <= t < r['end_tick'] for r in gate.get(key, ())):
            return False
    return any(r.get('section_id', sid) == sid and r['start_tick'] <= t < r['end_tick']
               for r in gate.get('texture_onset_intervals', gate.get('allowed_onset_intervals', ())))


def locked(guitar, note):
    return (any(note.get(k) for k in ('locked', '_locked', 'manual_locked', 'user_locked',
                                      'lock_fingering', 'locked_fields', 'reviewed_pluck_id', 'selection_action_id'))
            or any(note.get('id') in guitar.get(k, ()) for k in ('locked_note_ids', 'manual_locked_note_ids')))


def freeze(guitar):
    return dict(positions=guitar['hand_positions'],
                leads={n['id']: n for n in guitar['notes'] if n.get('role') == 'instrumental_melody'},
                techniques=guitar.get('instrumental_techniques', []))
