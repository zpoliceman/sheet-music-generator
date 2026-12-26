"""保音持续按弦与整句八度衔接：初次吉他先建立原音高请求，再统一规划整句及完整声部。"""
from copy import deepcopy


# 保音持续按弦与整句八度衔接：新增通用初始配音入口，避免高音在旧逐音0／±12初始化处提前失败。
# 歌词自动加载与伴随声部音区保护：修改允许明确来源的既有伴随音区，仍执行原整句旋律／全部持续按弦规划。
# def arrange_phrase_guitar(shared, vocal, capo=None):
def coincident_fillings(shared, guitar, tick):
    """只试失败处往前一小节内，与低音同时拨、上面还有主旋律的自动和声音。"""
    from guitar_generated_companion_voicing import eligible
    from guitar_complete_grip_motion import locked_note_ids
    section = next((s for s in shared['sections'] if s['start_tick'] <= tick < s['end_tick']), None)
    if not section or section['kind'] not in ('intro', 'interlude', 'outro'):
        return []
    begin = max(section['start_tick'], tick - shared['statistics']['bar_ticks'])
    notes = [n for n in guitar['notes'] if n['start_tick'] <= tick and n['end_tick'] > begin]
    bass_ticks = {n['start_tick'] for n in notes if n['role'] == 'bass'}
    melody = [n for n in notes if n.get('source_melody_id')]
    locked = locked_note_ids(guitar)
    candidates = [n for n in notes if n['start_tick'] >= begin and n['start_tick'] in bass_ticks
                  and eligible(n) and n['id'] not in locked and n.get('generated_companion_chord_pitch_classes')
                  and any(m['start_tick'] <= n['start_tick'] < m['end_tick'] for m in melody)]
    return sorted(candidates, key=lambda n: (-n['start_tick'], n['id']))


def initial_guitar_requests(shared, vocal, capo=None, companion_reference=None, fixed_capo=False, articulation_policy_version=1, source_phrase_version=0, vocal_entry_handover_version=0, companion_voicing_version=2, local_filling=None):
    from accompaniment_arrange import TUNING, arrange_guitar, harmony_at
    from guitar_capo import apply_capo, capo_at
    from guitar_instrumental_register import prepare_instrumental_register, fingerprint
    scaffold = deepcopy(shared)
    scaffold['instrumental_melody'] = []
    guitar = arrange_guitar(scaffold, vocal, capo)
    if fixed_capo:
        initial=guitar['configuration']['capo_fret']
        guitar['configuration'].update(capo_segments=[{'start_tick':0,'end_tick':vocal['statistics']['total_ticks'],
            'start_measure':1,'capo_fret':initial,'key':vocal['notation']['key']['label'],
            'reason':'complete_instrumental_requests_require_fixed_capo'}],fixed_capo_entire_song=True,
            capo_policy={'version':1,'candidates':[],'complete_source_register_fallback':True})
    else:
        apply_capo(shared, vocal, guitar)
    guitar['configuration'].update(source_register_input_version=2,
                                    instrumental_register_strategy_version=2,
                                    instrumental_register_voicing_version=2)
    # 尾段原声局部补证：新增首次v2同步转调后，实际变调夹接管原按弦时正确释放手指；旧来源重放不启用。
    if vocal.get('first_source_meter_correction',{}).get('version') in (2,3,4):
        guitar['configuration']['capo_covered_hold_transition_version']=1
    if type(articulation_policy_version) is not int or articulation_policy_version not in (1,2):
        raise ValueError('未知初次吉他持续／重拨策略。')
    if articulation_policy_version==2:
        guitar['configuration']['guitar_articulation_policy_version']=2
    if type(source_phrase_version) is not int or source_phrase_version not in (0, 1):
        raise ValueError('未知初次原始逻辑乐句策略。')
    if source_phrase_version:
        if articulation_policy_version != 2:
            raise ValueError('原始逻辑乐句策略需要明确的新版持续／重拨来源。')
        guitar['configuration']['instrumental_source_phrase_version'] = source_phrase_version
        guitar['configuration']['instrumental_register_strategy_version'] = 3
    if type(vocal_entry_handover_version) is not int or vocal_entry_handover_version not in (0, 1, 2):
        raise ValueError('未知初次自动唱段低音交接策略。')
    if vocal_entry_handover_version:
        if articulation_policy_version != 2:
            raise ValueError('新唱段低音交接需要明确的持续／重拨来源。')
        guitar['configuration']['vocal_entry_handover_version'] = vocal_entry_handover_version
    requests = []
    for index, source in enumerate(shared.get('instrumental_melody', [])):
        begin = source['start_tick']
        # 保音持续按弦与整句八度衔接：修改避免默认参数提前读取缺少的duration；显式结束与时长均可作为来源。
        # end = source.get('end_tick', begin + source['duration_ticks'])
        end = source['end_tick'] if 'end_tick' in source else begin + source['duration_ticks']
        pitch = source['pitch_midi']
        capo_fret = capo_at(guitar, begin)
        chord = harmony_at(shared, begin)
        requests.append({'id': f'guitar_source_request_{index + 1:05d}',
                         'source_melody_id': source['id'], 'pitch_midi': pitch,
                         'source_request_pitch_midi': pitch,
                         # 两曲来源补证与首次生成：新增保留来源音区与段身份；此前转请求时丢失，导致自然音区交接未进入通用分句。
                         'source_backbone_pitch_midi':source.get('source_backbone_pitch_midi',pitch),
                         'source_backbone_section_id':source.get('section_id'),
                         'start_tick': begin, 'end_tick': end,
                         'string': 1, 'fret': pitch - TUNING[1] - capo_fret,
                         'finger': 1, 'hand_position': 1, 'velocity': 92,
                         'role': 'instrumental_melody', 'section': source['section'],
                         'source': source.get('source', 'source_instrumental_melody'),
                         'source_attack_seconds': source.get('source_start_seconds', source.get('start_seconds')),
                         'chord_id': chord['id']})
    guitar['notes'] = sorted(guitar['notes'] + requests, key=lambda note: (note['start_tick'], note['id']))
    # 歌词自动加载与伴随声部音区保护：新增只在显式的同源分析清单里有认可参考时保护伴随音区，不读取歌名或固定位置。
    if companion_reference is not None:
        from guitar_companion_register import make_protection
        guitar['initial_companion_register_protection'] = make_protection(companion_reference, shared, vocal, guitar)
    if companion_voicing_version==3:
        from guitar_generated_companion_voicing import bind
        bind(shared,guitar)
    elif companion_voicing_version!=2:raise ValueError('未知初次自动伴随配音版本')
    if vocal_entry_handover_version == 1:
        from continuous_accompaniment_seed import bind_vocal_entry_prototype
        bind_vocal_entry_prototype(shared, guitar)
    if isinstance(local_filling, list):
        from guitar_local_filling import apply_edits
        apply_edits(shared, guitar, local_filling)
    elif local_filling is not None:
        note = next((n for n in coincident_fillings(shared, guitar, local_filling['failure_tick'])
                     if n['id'] == local_filling['note_id']), None)
        if note is None:
            raise ValueError('局部减音与本次夹位、低音或原声旋律不符。')
        guitar['local_filling_omission'] = {**local_filling, 'original_note': deepcopy(note)}
        guitar['notes'].remove(note)
    if vocal_entry_handover_version == 2:
        # 二版只绑定局部减音后实际留下的自动伴奏。
        from continuous_accompaniment_seed import bind_vocal_entry_prototype
        bind_vocal_entry_prototype(shared, guitar)
    return guitar, requests


def _arrange_phrase_guitar(shared, vocal, capo=None, companion_reference=None, provisional_vocal=False, fixed_capo=False, reconcile=False, voice_context=None, local_filling=None):
    from guitar_instrumental_register import prepare_instrumental_register, fingerprint
    articulation_version=2 if voice_context is not None else 1
    source_phrase_version = 1 if voice_context is not None else 0
    vocal_entry_handover_version = 2 if voice_context is not None else 0
    companion_voicing_version=3 if voice_context is not None else 2
    guitar, requests = initial_guitar_requests(shared, vocal, capo, companion_reference, fixed_capo,
        articulation_policy_version=articulation_version, source_phrase_version=source_phrase_version,
        vocal_entry_handover_version=vocal_entry_handover_version,companion_voicing_version=companion_voicing_version,
        local_filling=local_filling)
    raw_fingerprint = fingerprint(guitar['notes'])
    # 声部合并后会换一份音符列表，试改前还要回到最初的列表核对。
    raw_for_edits = guitar.copy()
    if provisional_vocal:
        # 新生成的唱段只是原型，随后由共同和声和稳定右手重新编配；
        # 此处先规划器乐原音请求，不把尚未采用的唱段指型当成认可边界。
        from guitar_instrumental_register import editable_notes
        identities = editable_notes(shared, guitar)
        subset = deepcopy(guitar)
        subset['notes'] = [n for n in subset['notes'] if n['id'] in identities]
        if voice_context is not None:
            from guitar_voice_reduction import apply_plan
            subset = apply_plan(shared, vocal, subset, voice_context, {'version': 1, 'capo': capo,
                'fixed_capo': fixed_capo, 'articulation_policy_version': articulation_version,
                'source_phrase_version': source_phrase_version,
                'vocal_entry_handover_version': vocal_entry_handover_version,
                'companion_voicing_version':companion_voicing_version,
                **({'local_filling': local_filling} if local_filling else {})})
            guitar['notes'] = [n for n in guitar['notes'] if n['id'] not in identities] + deepcopy(subset['notes'])
            guitar['notes'].sort(key=lambda n: (n['start_tick'], n['id']))
            guitar['guitar_voice_plan'] = deepcopy(subset['guitar_voice_plan'])
            guitar['configuration']['guitar_voice_reduction_version'] = 1
            guitar['configuration']['instrumental_clarity_voice_guard_version'] = subset['configuration']['instrumental_clarity_voice_guard_version']
            attacks = {n['start_tick'] for n in guitar['notes']}
            guitar['attack_events'] = [event for event in guitar.get('attack_events', []) if event['start_tick'] in attacks]
        if reconcile and voice_context is None:
            from guitar_initial_feasibility import reconcile_unisons
            subset,reconciliation=reconcile_unisons(shared,subset)
            after={n['id']:n for n in subset['notes']}
            guitar['notes']=[deepcopy(after.get(n['id'],n)) for n in guitar['notes'] if n['id'] not in identities or n['id'] in after]
            attacks={n['start_tick'] for n in guitar['notes']}
            guitar['attack_events']=[event for event in guitar.get('attack_events',[]) if event['start_tick'] in attacks]
            guitar['initial_prototype_reconciliation']=reconciliation
            raw_fingerprint=fingerprint(guitar['notes'])
        try:
            subset = prepare_instrumental_register(shared, vocal, subset)
        except ValueError as error:
            error.initial_capo=guitar['configuration']['capo_fret']
            error.initial_capo_has_changes=len(guitar['configuration'].get('capo_segments',[]))>1
            tick = getattr(error, 'register_failure_tick', None)
            if tick is not None:
                error.active_notes = [{'role':n['role'],'pitch':n['pitch_midi'],'start_tick':n['start_tick']}
                                      for n in subset['notes'] if n['start_tick'] <= tick < n['end_tick']]
            if tick is not None and voice_context is not None and not getattr(error,'melody_range_conflict',False):
                from guitar_local_filling import candidates
                error.local_fillings = []
                for at in getattr(error,'register_conflict_ticks',[tick]):
                    projected = candidates(shared, subset, at)
                    error.local_fillings.extend(choice for choice in candidates(shared, raw_for_edits, at)
                                                if choice in projected)
            raise
        planned = {n['id']: n for n in subset['notes']}
        guitar['notes'] = [deepcopy(planned.get(n['id'], n)) for n in guitar['notes']]
        guitar['instrumental_register_preparations'] = deepcopy(subset.get('instrumental_register_preparations', []))
        if voice_context is not None:
            # The source notes now have the solved finger positions. Do not leave
            # the provisional chord scaffold's stale hand-position timeline behind.
            active_notes = subset['notes']
            positions = {p['tick']: deepcopy(p) for p in guitar.get('hand_positions', [])
                         if not any(n['start_tick'] <= p['tick'] < n['end_tick'] for n in active_notes)}
            positions.update({p['tick']: deepcopy(p) for p in subset.get('hand_positions', [])})
            guitar['hand_positions'] = [positions[t] for t in sorted(positions)]
        guitar['prototype_preparation_scope'] = 'instrumentals_only_vocal_prototype_not_frozen'
    else:
        guitar = prepare_instrumental_register(shared, vocal, guitar)
    by_id={n['id']:n for n in guitar['notes']}
    if guitar.get('guitar_voice_plan'):
        from guitar_articulation_plan import verify_realizations
        verify_realizations(guitar, guitar['guitar_voice_plan']['articulation'])
        guitar['guitar_voice_plan']['initial_register_pitches'] = {n['id']: n['pitch_midi'] for n in guitar['notes'] if n.get('source_request_pitch_midi') is not None}
    elif any(request['id'] not in by_id or any(by_id[request['id']].get(key)!=request.get(key)
           for key in ('start_tick','end_tick','source_request_pitch_midi')) for request in requests):
        raise ValueError('初次编配丢失或改变了原声器乐请求，拒绝继续。')
    guitar['configuration']['maximum_fret'] = 12
    guitar['initial_phrase_register_preparation'] = {
        'version': 3 if guitar.get('guitar_voice_plan') else 2, 'source_notes_sha256': raw_fingerprint,
        'result_notes_sha256': fingerprint(guitar['notes']),
        'all_source_melody_requests_retained': True, 'individual_note_octave_folding': False}
    return guitar


def vocal_capo_profiles(shared):
    """每次出现的唱段和弦单独计数，按它实际唱了多少拍计算持握负担。"""
    from accompaniment_arrange import grip_info
    from guitar_full_grips import song_grip
    from score_export import PPQ
    sung = []
    for section in shared.get('sections', []):
        if section['kind'] != 'vocal':
            continue
        for chord in shared['harmony']:
            start = max(section['start_tick'], chord['start_tick'])
            end = min(section['end_tick'], chord['end_tick'])
            if end > start and chord['name'] != 'N.C.':
                sung.append((start, end, (chord['root_pc'], chord['quality'], chord['bass_pc'])))
    if not sung:
        return []
    profiles = []
    for capo in range(5):
        score = wide = switches = 0
        previous = None
        for start, end, key in sung:
            grip = dict(song_grip(*key, capo, compact=True))
            hand = grip_info(grip) if grip else None
            if not hand:
                score += 6 * (end-start)
                previous = None
                continue
            barre = hand['barre']
            is_wide = bool(barre and barre[1]-barre[0] >= 4)
            wide += int(is_wide)
            if is_wide and previous and previous[0] == start and previous[1] != key and previous[2]:
                switches += 1
            score += (end-start) * (3*is_wide + (0 not in grip.values()) + (max(grip.values())>4))
            previous = end, key, is_wide
        score += PPQ * (wide + switches)
        profiles.append(dict(capo=capo, difficulty=score, wide=wide, consecutive=switches,
                             sung_ticks=sum(end-start for start,end,_ in sung)))
    return sorted(profiles, key=lambda row:(row['difficulty'], row['capo']))


def vocal_capo_order(shared):
    return [row['capo'] for row in vocal_capo_profiles(shared)]


def arrange_phrase_guitar(shared, vocal, capo=None, companion_reference=None, provisional_vocal=False, voice_context=None):
    """Keep a feasible original plan; otherwise revisit upstream automatic choices."""
    if not provisional_vocal:
        return _arrange_phrase_guitar(shared,vocal,capo,companion_reference,False)
    if voice_context is not None:
        from guitar_local_filling import choose_capo
        return choose_capo(shared, vocal, capo, companion_reference, voice_context,
                           vocal_capo_profiles(shared), _arrange_phrase_guitar)
    # 旧工程的乐句和声部按生成时的配方重放。
    from guitar_initial_feasibility import register_conflict
    try:
        return _arrange_phrase_guitar(shared,vocal,capo,companion_reference,True)
    except ValueError as error:
        initial = getattr(error,'initial_capo',capo)
        if initial is None or not register_conflict(error):
            raise
        first_error = error
        choices = []
        if getattr(error,'initial_capo_has_changes',False):
            choices.append((initial,True,False))
        choices.append((initial,False,True))
        if capo is None:
            for candidate in sorted(range(5),key=lambda c:(abs(c-initial),c)):
                if candidate != initial:
                    choices.extend(((candidate,True,False),(candidate,True,True)))
        attempts = [dict(initial_capo=initial,automatic_changes=True,reconciled=False,reason=str(error)[:600])]
    for candidate,fixed,reconcile in choices:
        try:
            result = _arrange_phrase_guitar(shared,vocal,candidate,companion_reference,True,fixed,reconcile)
        except ValueError as error:
            if not register_conflict(error):
                raise
            attempts.append(dict(initial_capo=candidate,automatic_changes=not fixed,reconciled=reconcile,reason=str(error)[:600]))
            continue
        result['initial_joint_feasibility'] = dict(version=1,original_initial_capo=initial,
            selected_initial_capo=result['configuration']['capo_fret'],fixed_capo_after_source_check=fixed,
            prototype_reconciliation_requested=reconcile,failed_attempts=attempts,all_source_requests_retained=True,
            maximum_fret=12,musical_accuracy_verified=False)
        return result
    raise ValueError('自动夹位和器乐配音在完整源音符约束下仍未找到可行路径。'+str(attempts)) from first_error
