"""Versioned rearticulation of generated companions at a new vocal entry.
A selected source lead, shared source realization or locked note is never shortened.
"""
from copy import deepcopy

POLICY={'version':1,'minimum_note_ticks':120,'scope':'generated_companion_to_arranged_vocal_entry',
        'source_attack_claimed':False,'source_lead_unchanged':True}


def eligible(note,plan):
    return (note['id'] in {n['id'] for n in plan['input_notes']} and
        note['id'] not in set(plan['core_ids'])|set(plan['locked_ids'])|{d['prototype_id'] for d in plan['decisions']} and
        note.get('role') in ('bass','harmony') and not note.get('source_melody_id') and
        note.get('source_request_pitch_midi') is None and not note.get('voice_realization_group') and
        note.get('source_voice_id') is None)


def candidate(shared,guitar,note,chord):
    from score_export import PPQ
    from guitar_capo import capo_at
    from guitar_right_hand_patterns import shape_for
    from accompaniment_arrange import TUNING
    tick=chord['start_tick'];pulse=int(PPQ*4/shared['timing']['meter'][1])
    if (not chord.get('phrase_id') or tick%pulse or not note['start_tick']<tick<note['end_tick']
            or tick-note['start_tick']<POLICY['minimum_note_ticks']):return None
    capo=capo_at(guitar,tick);shape,mapped=shape_for(chord,capo);string=mapped['B'];pitch=TUNING[string]+capo+shape['frets'][str(string)]
    if note['string']!=string or note['pitch_midi']!=pitch or pitch%12!=chord['bass_pc']:return None
    return dict(note_id=note['id'],old_end_tick=note['end_tick'],new_end_tick=tick,
        start_tick=note['start_tick'],pitch_midi=pitch,string=string,chord_id=chord['id'],
        reason='generated_companion_rearticulated_on_arranged_vocal_entry',requires_review=True)


def plan_entry_handovers(shared,guitar,repair_chords):
    if not repair_chords or not guitar.get('guitar_voice_plan'):return guitar
    from phrase_harmony_plan import arrangement_view
    active=arrangement_view(shared);result=deepcopy(guitar);records=[];plan=guitar['guitar_voice_plan']['articulation']
    for chord in sorted(active['harmony'],key=lambda h:h['start_tick']):
        if chord['id'] not in repair_chords:continue
        for note in result['notes']:
            if not eligible(note,plan):continue
            record=candidate(active,result,note,chord)
            if record:
                note['end_tick']=record['new_end_tick'];records.append(record)
    if records:
        result['guitar_voice_entry_handover']={'version':1,'policy':deepcopy(POLICY),'releases':records}
        result.setdefault('adjustments',[]).append(dict(type='generated_entry_same_pitch_rearticulation',releases=deepcopy(records),original_source_requests_unchanged=True))
    return result


def entry_records(arrangement):
    info=arrangement.get('guitar_voice_entry_handover')
    if not info:return []
    if info.get('version')!=1 or info.get('policy')!=POLICY:raise ValueError('未知吉他入口重拨规则。')
    plan=arrangement['guitar_voice_plan']['articulation'];records=info['releases']
    if not records or len({r['note_id'] for r in records})!=len(records) or any(not any(n['id']==r['note_id'] and eligible(n,plan) for n in plan['input_notes']) for r in records):
        raise ValueError('吉他入口重拨涉及主线、人工锁或未知音符。')
    return records


def project_generated_entry(note,arrangement,shared):
    records=entry_records(arrangement)
    if not records:return note
    matches=[r for r in records if r['note_id']==note['id']]
    if not matches:return note
    if shared is None:raise ValueError('吉他入口重拨缺少实际乐句来源。')
    from phrase_harmony_plan import arrangement_view
    record=matches[0];active=arrangement_view(shared);chord=next((h for h in active['harmony'] if h['id']==record['chord_id']),None)
    if chord is None or note['pitch_midi']%12!=record['pitch_midi']%12:raise ValueError('吉他入口重拨改变低音意义或缺少和声。')
    before={**note,'pitch_midi':record['pitch_midi'],'string':record['string']}
    if candidate(active,arrangement,before,chord)!=record:raise ValueError('吉他入口重拨不能由原持续区间和和弦重建。')
    if not any(n.get('phrase_harmony_generated') and n.get('role')=='bass' and n.get('chord_id')==chord['id'] and n['start_tick']==record['new_end_tick'] and n['pitch_midi']==record['pitch_midi'] and n['string']==record['string'] for n in arrangement['notes']):
        raise ValueError('吉他入口释放后没有对应的新同弦低音拨弦。')
    return {**note,'end_tick':record['new_end_tick']}
