"""Pack verified performance inputs for isolated, offline engraving and listening."""
from __future__ import annotations
import argparse
import gzip
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace

from accompaniment_policy import (performance_protocol_for, uses_precise_plan, uses_shared_plan,
                                  uses_transcribed_strum, uses_v311_plan)
from piano_v2_source import AUDIT, ROOT, PianoClock, iter_song_sources


def pack(folder, selection=()):
    audit = json.loads((ROOT / 'maintained/Piano_Stage2_全库审计.json').read_bytes())
    release = json.loads((ROOT / AUDIT).read_bytes())['release']['songs']
    folder.mkdir(exist_ok=True, parents=True)
    for num, (s, ref, row) in enumerate(zip(iter_song_sources(), audit['songs'], release, strict=True), 1):
        if selection and num not in selection:
            continue
        approved = ROOT / ref['file']
        if approved.exists():
            data = approved.read_bytes()
        else:
            from piano_v2_arrange import arrange_piano_v2
            data = json.dumps(arrange_piano_v2(s).to_dict(), ensure_ascii=False, allow_nan=False,
                              separators=(',', ':')).encode()
        a = json.loads(data)
        if (sha256(data).hexdigest() != ref['sha256'] or a['binding'] != s.binding
                or s.song != row['song'] or s.song != a['song'] or s.score_end_tick != a['score_end_tick']):
            raise ValueError(f'编配与验收记录不一致 {num}')
        tracks = {k: v for k, v in row['files'].items() if k.endswith('_audio')}
        blob = _pack_source(s, a, tracks, ref['sha256'])
        path = folder / f'{num:02}.json.gz'
        path.write_bytes(blob)
        print(path.name, s.song, len(blob), sha256(blob).hexdigest(), flush=True)


def verify_voice_snapshot(binding, ir, arrangement):
    from accompaniment_policy import has_motifs, MOTIF_FIELDS, validate_motifs
    from piano_v2_source import _digest
    if not has_motifs(binding):
        if ir.get('voice_policy_version') == '3.3' or 'motif_voices' in ir:
            raise ValueError('旧版钢琴快照不能混用 3.3 声部')
        return
    ids = validate_motifs(ir)
    if (binding.get('voice_policy_version') != '3.3'
            or binding.get('motif_sha256') != _digest([ir['lead_voice'], ir['motif_voices']])):
        raise ValueError('钢琴动机摘要或声部版本不一致')
    leads = {n['event_id']:n for n in ir['lead_voice']}
    played = set()
    for n in arrangement['notes']:
        if n.get('source_id') in ids or n.get('motif_id'):
            ref = leads.get(n.get('source_id'))
            if (not ref or n['source_id'] in played or n.get('verified_attack') is not True
                    or n.get('hand') != 'right' or n.get('voice_role') != 'melody'
                    or any(ref.get(k) != n.get(k) for k in MOTIF_FIELDS)
                    or n.get('source_start_seconds') != ref['start_seconds']
                    or (n['pitch_midi']-ref['pitch_midi']) % 12):
                raise ValueError('钢琴动机音符与来源不符')
            played.add(n['source_id'])
    skipped = {r.get('source_id') for r in arrangement.get('source_decisions', ())
               if r.get('reason') in ('outside_gate','no_verified_slot','short_window','same_slot','vocal_protection')}
    if uses_shared_plan(binding.get('accompaniment_policy_version')):
        skipped.update(r.get('source_id') for r in arrangement.get('source_decisions',())
                       if r.get('reason')=='source_replacement')
    if ids - played - skipped:
        raise ValueError('钢琴快照遗漏已验证动机')


def action_rows(groups):
    return [(r['section_id'],r['id'],r['start_tick'],r['action_span_ticks'],r['direction'],
             r['chord_id'],r['effective_gate_digest']) for r in groups if r.get('pattern_id')=='INST_PURE_STRUM']


def verify_strum_snapshot(binding,data,groups,notes,original=None):
    """逐声比对吉他原动作、快照与钢琴触键。右手和弦的各键共用同一动作编号。"""
    from strum_effective_gate import validate,allowed,FIELDS
    from piano_v2_source import _digest
    if not uses_transcribed_strum(binding.get('accompaniment_policy_version')):
        return
    try:
        original_digest = (binding['protocol_material']['metadata']['original_gate_digest']
                           if uses_precise_plan(binding.get('accompaniment_policy_version')) else None)
        gate = validate(data,original_gate_digest=original_digest)
        expected = action_rows(groups)
        if (binding['effective_gate_digest']!=data['effective_gate_digest']
                or binding['gate_adjustments_digest']!=data['gate_adjustments_digest']
                or binding['strum_actions_digest']!=_digest(expected)
                or original is not None and (any(original[k]!=data[k] for k in FIELDS)
                                            or expected!=action_rows(original['strum_groups']))):
            raise ValueError('钢琴快照与吉他逐声扫弦或门控绑定不一致')
        if original is not None and uses_precise_plan(binding.get('accompaniment_policy_version')):
            report = data.get('instrumental_arrangement_v2',data)
            if report.get('vocal_strum_transitions',[])!=original.get('vocal_strum_transitions',[]):
                raise ValueError('钢琴快照的演唱扫弦交接与吉他原报告不符')
        by_id = {r[1]:r for r in expected}
        played = set()
        for n in notes:
            if not (n.get('sweep') or n.get('source_id') in by_id or n.get('voice_role')=='strum'):
                continue
            row = (n['section_id'],n['source_id'],n['on_tick'],n['action_span_ticks'],n['sweep'],
                   n['chord_id'],n['effective_gate_digest'])
            if (by_id.get(n['source_id'])!=row or row[-1]!=binding['effective_gate_digest']
                    or n['written_end_tick']!=n['on_tick']+row[3] or not allowed(gate,row[0],row[2])):
                raise ValueError('钢琴触键的逐声扫弦来源或时值错误')
            if n['hand']=='right' and n['voice_role']=='strum':
                played.add(n['source_id'])
        if len(by_id)!=len(expected) or played!=by_id.keys():
            raise ValueError('钢琴扫弦快照缺失或重复动作')
    except (KeyError,TypeError) as exc:
        raise ValueError('钢琴逐声快照缺少必要字段') from exc


def verify_shared(binding,packet,notes):
    from accompaniment_plan_v38 import KEY, validate_snapshot, piano_allowed
    from piano_v2_source import _digest
    version = binding.get('accompaniment_policy_version')
    if not uses_shared_plan(version):
        packet_fields = {KEY,'piano_original_v38','guitar_actions_v38','protocol_material','protocol_leads',
                         'guitar_performance_v311'}
        shared_binding = {'performance_protocol','protocol_digest','protocol_material','snapshot_digest',
                          'observations_digest','cleanup_digest','music_digest','shared_plan_digest',
                          'piano_input_digest','guitar_actions_v38_digest'}
        if (packet_fields.intersection(packet) or shared_binding.intersection(binding)
                or 'timeline_v38' in packet.get('gate',{})):
            raise ValueError('旧版钢琴快照混入协议 5 或 6 的专属字段')
        return
    shared = packet.get(KEY)
    vocal = packet['accepted_vocal_project']
    protocol = performance_protocol_for(version)
    validate_snapshot(shared,vocal,protocol=protocol)
    from instrumental_entry_gate import instrument_sections
    from piano_v2_source import _clip, PianoClock, replay_input_digest
    clock = PianoClock(vocal)
    effective = shared['plan']['effective_sections']
    expected = list(_clip(list(instrument_sections(dict(sections=effective),clock)),clock))
    def ranges(sections):
        return [(s['kind'],s['section_id'],s['start_tick'],s['end_tick']) for s in sections]
    if ranges(packet['sections'])!=ranges(expected):
        raise ValueError('钢琴器乐段与共享生效分段不符')
    try:
        inputs = replay_input_digest(packet['shared_analysis'],packet['harmony_v2'],
                         packet['instrumental_arrangement_v2'],packet['polyphonic_ir'],
                         packet['sections'],packet['pure_strum_sections'])
        from accompaniment_observations_v38 import check
        check(packet['piano_original_v38'])
    except (TypeError,KeyError) as exc:
        raise ValueError(f'协议 {protocol} 钢琴重放输入缺失') from exc
    if (inputs!=binding.get('piano_input_digest') or _digest(packet.get('guitar_actions_v38'))!=binding.get('guitar_actions_v38_digest')
            or 'piano_original_v38' not in packet or 'harmony_v2' not in packet
            or packet['harmony_v2']['source_digest']!=binding['harmony_digest']
            or packet['chords']!=[c for m in packet['harmony_v2']['measures'] for c in m['events']]):
        raise ValueError(f'协议 {protocol} 的钢琴输入与吉他实奏或和声不符')
    if (binding.get('performance_protocol')!=protocol or not binding.get('protocol_digest')
            or binding.get('snapshot_digest')!=shared['digest']
            or binding['voice_sha256']!=_digest(vocal)
            or binding['timeline_sha256']!=_digest(packet['actual_measure_timeline'])
            or binding['observations_digest']!=shared['observations']['digest']
            or binding['cleanup_digest']!=shared['cleanup']['digest']
            or binding['music_digest']!=shared['cleanup']['music_digest']
            or binding['shared_plan_digest']!=shared['plan']['digest']
            or packet['gate']['shared_plan_digest']!=binding['shared_plan_digest']
            or any(not piano_allowed(packet['gate'],n) for n in notes)):
        raise ValueError(f'协议 {protocol} 钢琴人声、共享计划、实际起音或时间线不符')
    if uses_precise_plan(protocol):
        _verify_precise_protocol(binding,packet,protocol)
    elif 'protocol_material' in binding or 'protocol_leads' in packet:
        raise ValueError('协议 5 钢琴快照混入协议 6 的上游绑定')


def _verify_precise_protocol(binding, packet, expected_protocol):
    from accompaniment_policy import KEY, right_hand_for, pure_strum_policy_for
    from piano_v2_source import PianoClock, _clip, _digest
    proof = binding.get('protocol_material')
    if not isinstance(proof,dict) or not isinstance(proof.get('metadata'),dict):
        raise ValueError(f'钢琴快照缺少协议 {expected_protocol} 的上游绑定')
    raw_leads = packet.get('protocol_leads')
    if not isinstance(raw_leads,list):
        raise ValueError(f'协议 {expected_protocol} 钢琴快照缺少上游主奏事件')
    try:
        clipped_leads = list(_clip(raw_leads,PianoClock(packet['accepted_vocal_project'])))
    except (KeyError,TypeError) as exc:
        raise ValueError(f'协议 {expected_protocol} 钢琴快照的上游主奏事件有误') from exc
    if clipped_leads!=packet['polyphonic_ir']['lead_voice']:
        raise ValueError(f'协议 {expected_protocol} 钢琴主奏裁剪和上游事件不符')
    metadata = proof['metadata']
    expected = {k:binding[k] for k in (KEY,'snapshot_digest','shared_plan_digest','observations_digest',
                'cleanup_digest','music_digest','guitar_actions_v38_digest','effective_gate_digest',
                'gate_adjustments_digest')}
    expected.update(default_right_hand_policy_version=right_hand_for(binding[KEY]),
                    pure_strum_policy_version=pure_strum_policy_for(binding[KEY]),
                    lead_voice_digest=_digest(raw_leads),
                    clock_digest=_digest(packet['accepted_vocal_project']['timing']))
    if uses_v311_plan(expected_protocol):
        from instrumental_techniques import VERSION_V2
        from piano_original_v38 import verify_guitar_projection
        from guitar_performance_actions import validate_effective_bindings

        snapshot = packet['accompaniment_v38']
        guitar = packet.get('guitar_performance_v311')
        if not isinstance(guitar, dict) or _digest(guitar) != proof.get('fields_digest'):
            raise ValueError(f'协议 {expected_protocol} 钢琴快照的原吉他演奏表摘要不符')
        validate_effective_bindings(guitar)
        expected.update(technique_policy_version=VERSION_V2, acoustic_digest=snapshot['acoustic_v311']['digest'])
        verify_guitar_projection(snapshot, packet['guitar_actions_v38'], packet['gate'],
                                 PianoClock(packet['accepted_vocal_project']), guitar=guitar)
    elif 'guitar_performance_v311' in packet:
        raise ValueError('旧版钢琴快照混入协议 8 的吉他演奏表')
    different = [k for k,v in expected.items() if metadata.get(k)!=v]
    if different:
        raise ValueError(f'协议 {expected_protocol} 钢琴快照的上游字段不一致 '+', '.join(different))
    if (proof.get('version')!=expected_protocol or proof.get('evidence_digest')!=binding['evidence_digest']
            or any(not isinstance(proof.get(k),str) or len(proof[k])!=64 for k in ('seed_sha256','fields_digest'))
            or _digest(proof)!=binding['protocol_digest']):
        raise ValueError(f'协议 {expected_protocol} 钢琴快照的上游演奏摘要不符')


def _pack_source(s, a, tracks, digest):
    from accompaniment_policy import KEY, has_motifs, enabled
    if (a['binding'] != s.binding or enabled(s.binding) != enabled(s.instrumental_arrangement_v2)
            or s.binding.get(KEY) != s.instrumental_arrangement_v2.get(KEY)):
        raise ValueError('快照伴奏策略不一致')
    snapshot = dict(song=s.song, binding=s.binding, accepted_vocal_project=s.accepted_vocal_project,
                    actual_measure_timeline=s.actual_measure_timeline, gate=s.gate, chords=s.chords,
                    sections=s.sections, pure_strum_sections=s.pure_strum_sections,
                    polyphonic_ir={'lead_voice': s.polyphonic_ir['lead_voice']},
                    instrumental_arrangement_v2={'strum_groups':s.instrumental_arrangement_v2['strum_groups']},
                    tracks=tracks, summary=s.summary(), arrangement=a, arrangement_sha256=digest)
    if enabled(s.binding):
        snapshot['instrumental_arrangement_v2'][KEY] = s.binding[KEY]
    if uses_shared_plan(s.binding.get(KEY)):
        from piano_original_v38 import verify_record
        material = verify_record(s.accompaniment_v38,a)
        snapshot['piano_original_v38'] = material
        snapshot['guitar_actions_v38'] = s.guitar_actions_v38
        snapshot['harmony_v2'] = s.harmony_v2
        snapshot['shared_analysis'] = s.shared_analysis
        snapshot['polyphonic_ir']['inner_voices'] = s.polyphonic_ir['inner_voices']
        snapshot['instrumental_arrangement_v2'].update(
            pre_classification_leads=s.instrumental_arrangement_v2['pre_classification_leads'],
            replay=dict(evidence=dict(melody=dict(notes=s.instrumental_arrangement_v2['replay']['evidence']['melody']['notes']))))
        snapshot['accompaniment_v38'] = s.instrumental_arrangement_v2['replay']['evidence']['accompaniment_v38']
        if uses_precise_plan(s.binding[KEY]):
            snapshot['protocol_leads'] = s.protocol_leads
            if uses_v311_plan(s.binding['performance_protocol']):
                snapshot['guitar_performance_v311'] = s.guitar_performance_v311
            if s.instrumental_arrangement_v2.get('vocal_strum_transitions'):
                snapshot['instrumental_arrangement_v2']['vocal_strum_transitions'] = s.instrumental_arrangement_v2['vocal_strum_transitions']
        verify_shared(s.binding,snapshot,a['notes'])
    if uses_transcribed_strum(s.binding.get(KEY)):
        from strum_effective_gate import FIELDS
        snapshot.update({k:s.instrumental_arrangement_v2[k] for k in FIELDS})
        original = s.instrumental_arrangement_v2 if uses_precise_plan(s.binding.get(KEY)) else None
        verify_strum_snapshot(s.binding,snapshot,s.instrumental_arrangement_v2['strum_groups'],a['notes'],original)
    if has_motifs(s.binding):
        snapshot['polyphonic_ir'].update(voice_policy_version=s.polyphonic_ir['voice_policy_version'],
                                        motif_voices=s.polyphonic_ir['motif_voices'])
        verify_voice_snapshot(s.binding, snapshot['polyphonic_ir'], a)
    blob = gzip.compress(json.dumps(snapshot, ensure_ascii=False, allow_nan=False,
                                    separators=(',', ':')).encode(), compresslevel=4, mtime=0)
    return blob


def pack_export(folder, path):
    from piano_v2_source import load_export_source
    from piano_v2_arrange import arrange_piano_v2
    source = load_export_source(folder)
    arrangement = arrange_piano_v2(source).to_dict()
    data = json.dumps(arrangement, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode()
    Path(path).write_bytes(_pack_source(source, arrangement, source.binding['tracks'], sha256(data).hexdigest()))
    return source.summary()


def unpack(path, *, original=None):
    payload = json.loads(gzip.decompress(Path(path).read_bytes()))
    a = SimpleNamespace(**payload.pop('arrangement'))
    s = SimpleNamespace(**payload)
    s.clock = PianoClock(s.accepted_vocal_project)
    s.clock.actual_measure_timeline = s.actual_measure_timeline
    s.audio_origin_seconds = s.clock.seconds(0)
    s.score_end_tick = s.clock.total_ticks
    from accompaniment_policy import KEY, has_motifs, enabled
    if (enabled(s.binding) != enabled(s.instrumental_arrangement_v2)
            or s.binding.get(KEY) != s.instrumental_arrangement_v2.get(KEY)):
        raise ValueError('快照伴奏策略不一致')
    if s.binding != a.binding or s.score_end_tick != a.score_end_tick or s.song != a.song:
        raise ValueError('输入版本不一致')
    if original is not None and 'arrangements' in original:
        if uses_v311_plan(s.binding.get('performance_protocol')):
            protocol = original['arrangements']['guitar']['instrumental_voice_replay']['performance_protocol']
            if protocol['version'] != s.binding['performance_protocol'] or protocol['digest'] != s.binding['protocol_digest']:
                raise ValueError('钢琴快照与原工程吉他演奏协议摘要不符')
        original = original['instrumental_arrangement_v2']
    verify_shared(s.binding,payload,a.notes)
    verify_voice_snapshot(s.binding, s.polyphonic_ir, vars(a))
    verify_strum_snapshot(s.binding,payload,s.instrumental_arrangement_v2['strum_groups'],a.notes,original)
    if has_motifs(s.binding):
        s.motif_voices = s.polyphonic_ir['motif_voices']
        raw = json.dumps(vars(a),ensure_ascii=False,allow_nan=False,separators=(',',':')).encode()
        if sha256(raw).hexdigest() != s.arrangement_sha256:
            raise ValueError('钢琴编配摘要不一致')
    if uses_shared_plan(s.binding.get(KEY)):
        from piano_original_v38 import verify_record
        from piano_v2_arrange import arrange_piano_v2
        s.polyphonic_ir['sections'] = s.sections
        from piano_v2_source import _digest
        if verify_record(s.accompaniment_v38,vars(a))!=s.piano_original_v38:
            raise ValueError('钢琴快照原奏记录不一致')
        replayed = arrange_piano_v2(s).to_dict()
        if _digest(replayed)!=_digest(vars(a)):
            raise ValueError('钢琴快照离线重放结果不同')
    elif 'piano_original_v38' in getattr(a,'form_plan',{}):
        raise ValueError('旧版钢琴编配混入原奏快照字段')
    return s, a


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('folder', type=Path)
    parser.add_argument('selection', nargs='*', type=int)
    args = parser.parse_args()
    pack(args.folder, args.selection)
