"""连续源拍序与人声联合重解通用修复：区分旧自动循环、真实器乐和新编配的边界续音。"""
from copy import deepcopy

VOCAL_ENTRY_POLICY = {'version': 1, 'scope': 'fresh_automatic_vocal_bass_prototype',
                      'minimum_note_ticks': 120, 'use_actual_vocal_half_open_sections': True,
                      'new_entry_requires_same_pitch_and_string': True,
                      'source_lead_shared_voice_manual_lock_and_independent_voice_excluded': True,
                      'source_attack_claimed': False, 'requires_review': True}
VOCAL_ENTRY_POLICY_V2 = {**VOCAL_ENTRY_POLICY, 'version': 2,
                         'scope': 'fresh_automatic_vocal_bass_and_generated_harmony',
                         'harmony_requires_same_string_fret_and_pitch': True}


def _entry_policy(version):
    if type(version) is not int or version not in (1, 2):
        raise ValueError('未知唱段自动低音交接策略。')
    return VOCAL_ENTRY_POLICY if version == 1 else VOCAL_ENTRY_POLICY_V2


def _locked(note, arrangement):
    plan = arrangement.get('guitar_voice_plan', {}).get('articulation', {})
    locked = set(plan.get('locked_ids', [])) | set(arrangement.get('initial_companion_register_protection', {}).get('pitch_locks', {}))
    locked.update(arrangement.get('manual_locked_note_ids', []))
    locked.update(arrangement.get('configuration', {}).get('locked_note_ids', []))
    locked.update(plan.get('core_ids', []))
    locked.update(row['prototype_id'] for row in plan.get('decisions', []) if row.get('prototype_id'))
    return note['id'] in locked or any(note.get(field) for field in
        ('manual_locked', 'locked', 'user_locked', 'locked_pitch', 'manual_pitch_lock', 'locked_fields'))


def _automatic_vocal_bass(shared, arrangement, note):
    return (note.get('role') == 'bass' and not _locked(note, arrangement)
        and not note.get('source_melody_id') and note.get('source_request_pitch_midi') is None
        and not note.get('voice_realization_group') and note.get('source_voice_id') is None
        and any(section['kind'] == 'vocal' and section['start_tick'] <= note['start_tick'] < section['end_tick']
                for section in shared.get('sections', [])))


def _entry_prototype(shared, arrangement, note, version):
    if version == 1:
        return _automatic_vocal_bass(shared, arrangement, note)
    from guitar_generated_companion_voicing import PROTECTED
    if _locked(note, arrangement) or any(note.get(k) for k in PROTECTED):
        return False
    if note.get('role') == 'bass':
        return _automatic_vocal_bass(shared, arrangement, note)
    # 由初次编配的和弦配音器明确标记，不能仅凭伴奏角色或低音弦推断。
    return (note.get('role') == 'harmony' and note.get('section') == 'vocal'
            and note.get('source_request_pitch_midi') is None and note.get('source_voice_id') is None
            and note['pitch_midi'] % 12 in (note.get('generated_companion_chord_pitch_classes') or ())
            and any(s['kind'] == 'vocal' and s['start_tick'] <= note['start_tick'] < s['end_tick']
                    for s in shared.get('sections', ())))


def bind_vocal_entry_prototype(shared, guitar):
    """Called only by the new initial scaffold constructor, before user edits."""
    from guitar_instrumental_register import fingerprint
    version = guitar.get('configuration', {}).get('vocal_entry_handover_version', 1)
    policy = _entry_policy(version)
    notes = [deepcopy(note) for note in guitar['notes'] if _entry_prototype(shared, guitar, note, version)]
    guitar['vocal_entry_prototype_source'] = {'version': version, 'policy': deepcopy(policy),
        'notes': notes, 'notes_sha256': fingerprint(notes), 'manual_approval_claimed': False}


def _bound_vocal_prototypes(shared, arrangement):
    from workspace_location import local_path
    from score_export import read_json, sha256
    from guitar_instrumental_register import fingerprint
    info = arrangement.get('guitar_voice_plan', {})
    version = arrangement['configuration']['vocal_entry_handover_version']
    policy = _entry_policy(version)
    path = local_path(info.get('source_path', ''))
    local = arrangement.get('vocal_entry_prototype_source', {})
    if (info.get('vocal_entry_handover_version', 0) != version or not path.is_file()
            or sha256(path) != info.get('source_sha256')):
        raise ValueError('新唱段低音交接缺少绑定的初次原型来源。')
    source = read_json(path)
    stored = source['arrangement'].get('vocal_entry_prototype_source')
    if (source['recipe'].get('vocal_entry_handover_version', 0) != version or stored != local
            or source['arrangement']['configuration'].get('vocal_entry_handover_version', 0) != version
            or source['shared']['input_binding'] != shared['input_binding']
            or source['shared'].get('sections') != shared.get('sections')
            or local.get('version') != version or local.get('policy') != policy
            or fingerprint(local.get('notes', [])) != local.get('notes_sha256')):
        raise ValueError('新唱段低音原型、配方或来源摘要不一致。')
    if version == 2 and (len({n['id'] for n in local['notes']}) != len(local['notes'])
                         or not all(_entry_prototype(shared, source['arrangement'], n, version) for n in local['notes'])):
        raise ValueError('唱段交接原型重复或含受保护声部。')
    return {note['id']: note for note in local['notes']}, info['source_sha256'], source['arrangement']


def _fresh_entry_release(shared, arrangement, note, entries, originals, source_sha256):
    from guitar_right_hand_patterns import shape_for
    from guitar_capo import capo_at
    from accompaniment_arrange import TUNING
    original = originals.get(note['id'])
    version = arrangement.get('configuration', {}).get('vocal_entry_handover_version', 1)
    policy = _entry_policy(version)
    if original is None or not _entry_prototype(shared, arrangement, note, version):
        return None
    harmony = note['role'] == 'harmony'
    fields = ('id', 'start_tick', 'end_tick', 'pitch_midi', 'string', 'fret', 'role',
              'source_melody_id', 'source_request_pitch_midi', 'source_voice_id', 'voice_realization_group')
    if harmony:
        fields += ('chord_id', 'section', 'onset_origin', 'generated_companion_chord_pitch_classes')
    if any(note.get(field) != original.get(field) for field in fields):
        return None
    tick = next((tick for tick in entries if note['start_tick'] < tick < note['end_tick']), None)
    if tick is None or tick - note['start_tick'] < policy['minimum_note_ticks']:
        return None
    chord = next((chord for chord in shared.get('harmony', []) if chord['start_tick'] <= tick < chord['end_tick']), None)
    if chord is None:
        return None
    if harmony and (chord['start_tick'] != tick or not chord.get('phrase_id') or chord.get('name') == 'N.C.'):
        return None
    repair_entries = shared.get('method', {}).get('automatic_bass_change_entries', ())
    change = not harmony and chord['start_tick'] == tick and chord['id'] in repair_entries
    if not change and note['pitch_midi'] % 12 != chord.get('bass_pc'):
        return None
    capo = capo_at(arrangement, tick)
    shape, mapped = shape_for(chord, capo)
    string = mapped['B']
    fret = shape['frets'][str(string)]
    pitch = TUNING[string] + capo + fret
    if harmony and (note['fret'] != fret or capo_at(arrangement, note['start_tick']) != capo):
        return None
    if note['string'] != string or pitch % 12 != chord['bass_pc'] or (not change and note['pitch_midi'] != pitch):
        return None
    return {'note_id': note['id'], 'old_end_tick': note['end_tick'], 'new_end_tick': tick,
            'reason': ('generated_vocal_harmony_handed_to_same_bass' if harmony
                       else 'fresh_automatic_vocal_bass_handed_to_complete_entry'),
            'vocal_entry_handover_version': version,
            **({'fret': fret, 'prototype_role': note['role']} if harmony else {}),
            'source_prototype_notes_sha256': arrangement['vocal_entry_prototype_source']['notes_sha256'],
            'bound_source_sha256': source_sha256, 'original_attack_tick': note['start_tick'],
            'pitch_midi': pitch, 'string': string, 'entry_chord_id': chord['id'],
            **({'previous_pitch_midi': note['pitch_midi'], 'bass_change_at_chord_entry': True}
               if change and pitch != note['pitch_midi'] else {}),
            'source_attack_claimed': False, 'requires_review': True}


def validate_vocal_entry_handover(shared, vocal, arrangement):
    """Replay all new handovers from the bound full scaffold and actual result."""
    version = arrangement.get('configuration', {}).get('vocal_entry_handover_version', 0)
    if not version:
        if arrangement.get('guitar_voice_plan', {}).get('vocal_entry_handover_version') or arrangement.get('vocal_entry_prototype_source') or any(
                row.get('vocal_entry_handover_version') for row in arrangement.get('continuous_boundary_releases', [])):
            raise ValueError('唱段低音交接记录不能降级旧规则。')
        return {'valid': True, 'version': 0, 'handover_count': 0}
    _entry_policy(version)
    originals, _, scaffold = _bound_vocal_prototypes(shared, arrangement)
    if not shared.get('phrase_harmony_plan'):
        if arrangement.get('continuous_boundary_releases'):
            raise ValueError('唱段低音交接缺少完整乐句计划。')
        return {'valid': True, 'version': version, 'handover_count': 0}
    from phrase_harmony_plan import arrangement_view
    active = arrangement_view(shared, vocal)
    # Expected releases depend on the immutable initial scaffold. A newly added
    # current lock must reject a changed result, not erase an expected release.
    stage = deepcopy(scaffold)
    stage['guitar_voice_plan'] = {key: arrangement['guitar_voice_plan'][key]
        for key in ('source_path', 'source_sha256', 'vocal_entry_handover_version')}
    stage['notes'] = [deepcopy(note) for note in originals.values()]
    release_ordinary_boundary_tails(active, {'guitar': stage}, first_source=bool(vocal.get('first_source_meter_correction')))
    expected = stage.get('continuous_boundary_releases', [])
    provided = arrangement.get('continuous_boundary_releases', [])
    if provided != expected:
        raise ValueError('唱段低音交接记录不能从完整初次原型重建。')
    actual = {note['id']: note for note in arrangement['notes']}
    if len(actual) != len(arrangement['notes']):
        raise ValueError('唱段低音交接的演奏事件编号重复。')
    for row in expected:
        old = originals[row['note_id']]
        note = actual.get(row['note_id'])
        if (note is None or not _entry_prototype(shared, arrangement, note, version)
                or any(note.get(key) != old.get(key) for key in old if key != 'end_tick') or note['end_tick'] != row['new_end_tick']):
            raise ValueError('唱段低音交接改变原攻击或受保护原型：' + row['note_id'])
        attacks = [new for new in arrangement['notes'] if new.get('phrase_harmony_generated')
            and new.get('role') == 'bass' and new.get('chord_id') == row['entry_chord_id']
            and new['start_tick'] == row['new_end_tick'] and new['end_tick'] > new['start_tick']
            and new['pitch_midi'] == row['pitch_midi'] and new['string'] == row['string']]
        if len(attacks) != 1 or ('fret' in row and attacks[0].get('fret') != row['fret']):
            raise ValueError('唱段换低音时，指定琴弦上应当恰好拨一次记录的新音：' + row['note_id'])
        if 'fret' in row and any(n is not attacks[0] and n.get('string') == row['string']
                                  and n['start_tick'] <= row['new_end_tick'] < n['end_tick'] for n in actual.values()):
            raise ValueError('唱段交接的新起音与其他同弦发声冲突。')
    return {'valid': True, 'version': version, 'handover_count': len(expected)}


# 连续源拍序与人声联合重解通用修复：新增旧普通循环来源识别，不能把移轴后的自动模板当成器乐录音。
def synthetic_vocal_seed(note):
    return (note.get('section') == 'vocal' and note.get('role') in ('bass', 'harmony')
            and not note.get('source_melody_id') and (
                note.get('onset_origin') in ('arranged_common_pattern', 'arranged_meter_arpeggio')
                or note.get('phrase_harmony_generated')))


# 连续源拍序与人声联合重解通用修复：新增只关闭过期的自动循环；真实旋律/低音身份和源秒迁移保持。
def prepare_continuous_seeds(old_arrangements, fresh):
    for name, arrangement in fresh.items():
        old_by_id = {n['id']: n for n in old_arrangements[name]['notes']}
        notes = []; removed = []; retired_markers = []
        for note in arrangement['notes']:
            original_id = note['id']
            while original_id not in old_by_id and original_id.startswith('preserved_'):
                original_id = original_id[len('preserved_'):]
            old = old_by_id.get(original_id)
            if old and synthetic_vocal_seed(old) and note.get('section') != 'vocal':
                removed.append({'note_id': note['id'], 'source_note_id': old['id'],
                                'start_tick': note['start_tick'], 'end_tick': note['end_tick'],
                                'reason': 'obsolete_vocal_pattern_outside_new_vocal_range'})
                continue
            # 连续源拍序与人声联合重解通用修复：新增本轮/历史编配标志分离，历史保留音不能冒充本轮新和弦实音。
            if note.pop('phrase_harmony_generated', False):
                note['prior_phrase_harmony_generated'] = True
                retired_markers.append(note['id'])
            notes.append(note)
        removed_ticks = {n['start_tick'] for n in removed}
        present_ticks = {n['start_tick'] for n in notes}
        arrangement['notes'] = notes
        arrangement['attack_events'] = [e for e in arrangement.get('attack_events', [])
            if e['start_tick'] not in removed_ticks or e['start_tick'] in present_ticks]
        arrangement['continuous_seed_provenance'] = {'version': 1,
            'obsolete_synthetic_notes': removed, 'retired_generation_markers': retired_markers,
            'real_instrumental_notes_removed': False}
        if 'beat_phase_seed' in arrangement:
            arrangement['beat_phase_seed']['source_notes'] = deepcopy(notes)
    return fresh


# 连续源拍序与人声联合重解通用修复：新增普通伴奏向新完整拍交接时释放旧续音，保留前面的真实攻击及器乐旋律。
# 尾段原声局部补证：修改首次已验来源的未定稿普通伴奏也正确交接完整拍；旧工程默认仍按旧条件。
# def release_ordinary_boundary_tails(shared, originals):
#     if not shared.get('continuous_source_meter'):
def release_vocal_tails_at_lead(shared, guitar):
    """Before freezing the phrase boundary, hand a string to a selected lead attack."""
    leads = {}
    sections = shared.get('sections', ())
    for n in guitar['notes']:
        if (n.get('role') == 'instrumental_melody' and n.get('source_melody_id')
                and n.get('string') and any(s['kind'] != 'vocal' and
                    s['start_tick'] <= n['start_tick'] < s['end_tick'] for s in sections)):
            leads.setdefault(n['string'], []).append(n)
    releases = []
    for n in guitar['notes']:
        if (n.get('section') != 'vocal' or n.get('role') not in ('bass', 'harmony')
                or n.get('onset_origin') != 'observed' or n.get('source_melody_id')
                or n.get('source_request_pitch_midi') is not None or n.get('voice_realization_group')
                or n.get('source_voice_id') is not None or _locked(n, guitar)):
            continue
        boundary = next((s['end_tick'] for s in sections if s['kind'] == 'vocal'
                         and s['start_tick'] <= n['start_tick'] < s['end_tick']), None)
        if boundary is None:
            continue
        lead = min((m for m in leads.get(n.get('string'), ())
                    if boundary <= m['start_tick'] < n['end_tick']),
                   key=lambda m: m['start_tick'], default=None)
        if lead and lead['start_tick'] - n['start_tick'] >= VOCAL_ENTRY_POLICY['minimum_note_ticks']:
            releases.append(dict(note_id=n['id'], next_source_note_id=lead['id'], string=n['string'],
                                 old_end_tick=n['end_tick'], new_end_tick=lead['start_tick']))
            n['end_tick'] = lead['start_tick']
    if releases:
        guitar['instrumental_entry_releases'] = releases


def release_ordinary_boundary_tails(shared, originals, first_source=False):
    if not shared.get('continuous_source_meter') and not first_source:
        return originals
    from phrase_harmony_arrange import ordinary
    if first_source and 'guitar' in originals:
        release_vocal_tails_at_lead(shared, originals['guitar'])
    from score_export import PPQ
    pulse = int(PPQ * 4 / shared['timing']['meter'][1])
    entries = sorted({p['start_tick'] for p in shared.get('phrase_harmony_plan', {}).get('phrases', [])
                      if not p['action'].startswith('preserve_source') and not p['start_tick'] % pulse})
    for arrangement in originals.values():
        version = arrangement.get('configuration', {}).get('vocal_entry_handover_version', 0)
        if type(version) is not int or version not in (0, 1, 2):
            raise ValueError('未知唱段自动低音交接策略。')
        prototypes, source_sha256, _ = _bound_vocal_prototypes(shared, arrangement) if version else ({}, None, None)
        releases = []
        for note in arrangement['notes']:
            if version:
                if not ordinary(shared, note):
                    record = _fresh_entry_release(shared, arrangement, note, entries, prototypes, source_sha256)
                    if record:
                        note['end_tick'] = record['new_end_tick']
                        releases.append(record)
                continue
            if (ordinary(shared, note) or note.get('section') != 'vocal'
                    or note.get('role') not in ('bass', 'harmony') or note.get('source_melody_id')):
                continue
            entry = next((t for t in entries if note['start_tick'] < t < note['end_tick']), None)
            if entry is None:
                continue
            releases.append({'note_id': note['id'], 'old_end_tick': note['end_tick'], 'new_end_tick': entry,
                             'reason': 'ordinary_sustain_released_for_complete_beat_rearticulation'})
            note['end_tick'] = entry
        arrangement['continuous_boundary_releases'] = releases
    return originals
