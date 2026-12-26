"""Bind a fresh guitar edition to the exact pre-harmony project for voice-plan replay."""
from copy import deepcopy
from accompaniment_policy import (KEY, CURRENT, uses_transcribed_strum, MOTIF_FIELDS, enabled, freeze, right_hand_for, uses_vocal_strum,
                                  validate_motifs, voice_for, performance_protocol_for, pure_strum_policy_for,
                                   uses_continuity, is_vocal_right_hand, vocal_planner, pure_strum_module, uses_shared_plan,
                                   uses_precise_plan, uses_v310_plan, uses_v311_plan, uses_v312_plan)
from guitar_pattern_selection import has_selection
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile

from harmonic_drum_adaptive import is_current, replay_evidence, restore_evidence
from instrumental_rhythm_v2 import prepare_default_instrumentals


PERFORMANCE_VERSION = 1
PERFORMANCE_FIELDS = ('default_right_hand_plan', 'default_pattern_actions', 'instrumental_techniques',
                      'pure_strum_sections', 'default_right_hand_policy_version',
                      'default_right_hand_config_digest', 'right_hand_policy_version', 'right_hand_config_digest')


def _performance_data(guitar):
    keys = PERFORMANCE_FIELDS
    if uses_transcribed_strum(guitar.get('default_right_hand_policy_version')):
        keys += ('notes','attack_events','hand_positions','finger_barres','fingering_diagrams','instrumental_arrangement_v2')
    if uses_v312_plan(guitar.get('default_right_hand_policy_version')):
        keys += ('guitar_harmony_coverage',)
    return {key: guitar[key] for key in keys if key in guitar}


def _protocol_metadata(binding, fields):
    evidence = binding.get('instrumental_evidence', {})
    if enabled(evidence) and uses_vocal_strum(evidence[KEY]):
        plan = fields.get('default_right_hand_plan', {})
        metadata = dict(accompaniment_policy_version=evidence[KEY],
                        default_right_hand_policy_version=fields.get('default_right_hand_policy_version'),
                        strum_evidence_digest=binding.get('vocal_strum_evidence', {}).get('digest'),
                        recognition_config_digest=plan.get('recognition_config_digest'))
        if uses_continuity(evidence[KEY]):
            metadata.update(pure_strum_policy_version=evidence.get('pure_strum_policy_version'),
                            pure_strum_config_digest=evidence.get('pure_strum_config_digest'),
                            continuity_evidence_digest=plan.get('continuity_evidence_digest'))
        if uses_transcribed_strum(evidence[KEY]):
            metadata.update(vocal_strum_evidence_digest=metadata['strum_evidence_digest'],
                            strum_evidence_digest=binding.get('strum_evidence',{}).get('digest'),
                            effective_gate_digest=evidence['effective_gate_digest'],
                            gate_adjustments_digest=evidence['gate_adjustments_digest'],
                            clock_digest=evidence['clock_digest'],
                            harmony_evidence_digest=binding.get('harmony_evidence',{}).get('sha256'),
                            print_reprojected=binding.get('print_reprojected',False))
        if uses_shared_plan(evidence[KEY]):
            snapshot = evidence['accompaniment_v38']
            from score_audio_delivery import PLAYBACK_DYNAMICS_VERSION
            metadata.update(playback_dynamics_version=PLAYBACK_DYNAMICS_VERSION,snapshot_digest=snapshot['digest'],shared_plan_digest=snapshot['plan']['digest'],
                            observations_digest=snapshot['observations']['digest'],
                            cleanup_digest=snapshot['cleanup']['digest'],music_digest=snapshot['cleanup']['music_digest'])
        if uses_precise_plan(evidence[KEY]):
            from harmony_v2_guitar import _digest
            from piano_v2_source import guitar_source_actions
            metadata.update(original_gate_digest=_digest(evidence['original_gate']),
                            lead_voice_digest=_digest(evidence['melody']['polyphonic_ir']['lead_voice']),
                            guitar_actions_v38_digest=_digest(guitar_source_actions(fields,precise=True)))
        if uses_v310_plan(evidence[KEY]) and plan.get('picking_spacing_omissions'):
            omitted = {ref for row in plan['picking_spacing_omissions'] for ref in row['evidence_refs']}
            played = {n['source_picking_ref'] for n in fields['notes'] if 'source_picking_ref' in n}
            if uses_v311_plan(evidence[KEY]):
                played.update(n['source_recovery_ref'] for n in fields['notes'] if 'source_recovery_ref' in n)
            if omitted - played:
                metadata['picking_spacing_omitted_refs'] = sorted(omitted - played, key=lambda r: (isinstance(r,str),r))
        if uses_v311_plan(evidence[KEY]):
            metadata.update(technique_policy_version=plan['technique_policy_version'],
                            acoustic_digest=snapshot['acoustic_v311']['digest'])
        return metadata
    return {}


def protocol6_material(binding, fields, metadata=None):
    """The piano packet carries this opening of the guitar's protocol-6 digest."""
    from harmony_v2_guitar import _digest
    if metadata is None:
        metadata = _protocol_metadata(binding,fields)
    return dict(version=6,seed_sha256=binding['sha256'],route_sha256=binding.get('route_sha256'),
                evidence_digest=binding['instrumental_evidence']['digest'],
                fields_digest=_digest(fields),metadata=metadata)


def protocol7_material(binding, fields, metadata=None):
    return dict(protocol6_material(binding,fields,metadata),version=7)


def precise_protocol_material(binding, fields, metadata=None):
    if metadata is None:
        metadata = _protocol_metadata(binding, fields)
    return dict(protocol6_material(binding, fields, metadata), version=performance_protocol_for(metadata[KEY]))


def _performance_digest(binding, fields):
    from harmony_v2_guitar import _digest
    metadata = _protocol_metadata(binding,fields)
    if metadata:
        if uses_precise_plan(metadata[KEY]):
            return _digest(precise_protocol_material(binding,fields,metadata))
        return _digest([performance_protocol_for(metadata[KEY]), binding['sha256'], binding.get('route_sha256'),
                        binding['instrumental_evidence']['digest'], fields, metadata])
    return _digest([PERFORMANCE_VERSION, binding['sha256'], binding.get('route_sha256'),
                    binding.get('instrumental_evidence', {}).get('digest'), fields])


def _bind_performance(guitar, binding):
    from guitar_performance_actions import validate_effective_bindings
    fields = _performance_data(guitar)
    if fields:
        validate_effective_bindings(guitar)
    metadata = _protocol_metadata(binding,fields)
    version = performance_protocol_for(metadata[KEY]) if metadata else PERFORMANCE_VERSION
    binding['performance_protocol'] = dict(version=version, fields=deepcopy(fields),
                                           digest=_performance_digest(binding, fields), **metadata)


def _validate_protocol(binding, guitar, shared):
    """从器乐策略推导协议版本，逐项比较已保存字段、实际字段及原曲观测。"""
    from harmony_v2_guitar import _digest
    protocol = binding.get('performance_protocol')
    fields = _performance_data(guitar)
    plan = fields.get('default_right_hand_plan', {})
    evidence = binding.get('instrumental_evidence', {})
    summary = guitar.get('instrumental_arrangement_v2', {})
    policy = evidence.get(KEY)
    if (not isinstance(protocol,dict) or not isinstance(plan,dict) or not binding.get('sha256')
            or not isinstance(protocol.get('fields'),dict) or type(protocol.get('version')) is not int
            or _digest(protocol['fields']) != _digest(fields) or summary.get(KEY) != policy):
        raise ValueError('默认右手协议、实际演奏字段或伴奏版本不一致')
    if uses_shared_plan(policy):
        from accompaniment_plan_v38 import validate_snapshot
        from accompaniment_observations_v38 import validate
        snapshot = evidence.get('accompaniment_v38')
        validate_snapshot(snapshot,protocol=performance_protocol_for(policy),
                          ir=evidence['melody']['polyphonic_ir'] if uses_v312_plan(policy) else None)
        validate(snapshot['observations'],shared,binding['strum_evidence'])
        if (plan.get('shared_plan_digest')!=snapshot['plan']['digest']
                or evidence['gate'].get('shared_plan_digest')!=snapshot['plan']['digest']):
            raise ValueError('共享计划未绑定到右手和门控')
    elif 'accompaniment_v38' in evidence:
        raise ValueError('历史版本混入协议 5 快照')
    if not uses_transcribed_strum(policy) and 'strum_evidence' in binding:
        raise ValueError('历史协议不能混入逐声证据')
    if enabled(evidence) and uses_vocal_strum(policy):
        planner = vocal_planner(right_hand_for(policy))
        from default_guitar_patterns import load_patterns
        from vocal_guitar_strum_evidence import validate_evidence
        vocal = binding.get('vocal_strum_evidence')
        validate_evidence(vocal,shared,evidence)
        expected = performance_protocol_for(policy)
        if uses_v311_plan(policy):
            from instrumental_techniques import VERSION_V2

            if any(r.get('technique_policy_version') != VERSION_V2 for r in (plan, evidence, summary, protocol)):
                raise ValueError(f'协议 {expected} 的发声音符与技巧策略版本不符')
        if uses_transcribed_strum(policy):
            from strum_transcription_evidence import validate_evidence as validate_full
            from strum_effective_gate import validate
            validate(evidence)
            record = binding.get('strum_evidence')
            validate_full(record,shared,vocal,evidence)
            if (plan.get('strum_evidence_digest')!=record['digest']
                    or any(summary.get(k)!=evidence[k] for k in ('effective_gate_digest','gate_adjustments_digest'))
                    or binding.get('format')!='embedded' or not isinstance(binding.get('seed'),str)
                    or hashlib.sha256(binding.get('seed','').encode()).hexdigest()!=binding['sha256']):
                raise ValueError('协议 4 逐声证据、内嵌来源或门控摘要不符')
        if uses_continuity(policy):
            pure = pure_strum_policy_for(policy)
            module = pure_strum_module(pure)
            config = (module.bound_config(evidence.get('pure_strum_config_digest')) if pure in (3,4)
                      else module.pure_strum_config_digest())
            if (any(type(row.get('pure_strum_policy_version')) is not int
                    or row['pure_strum_policy_version'] != pure or row.get('pure_strum_config_digest') != config
                    for row in (evidence, summary, protocol))
                    or not isinstance(plan.get('continuity_evidence'), dict)
                    or plan.get('continuity_evidence_digest') != _digest(plan['continuity_evidence'])):
                raise ValueError('纯扫弦策略、配置或持续节奏证据摘要不符')
        if (protocol['version'] != expected or type(plan.get('version')) is not int or plan.get('version') != 2
                or not set(PERFORMANCE_FIELDS[:6]) <= fields.keys()
                or fields.get('default_right_hand_policy_version') != right_hand_for(policy)
                or plan.get('policy_version') != right_hand_for(policy)
                or plan.get('config_digest') != load_patterns()[1]
                or fields['default_right_hand_config_digest'] != plan['config_digest']
                or plan.get('vocal_strum_evidence_digest' if uses_transcribed_strum(policy) else 'strum_evidence_digest') != vocal['digest']
                or plan.get('recognition_config_digest') != planner.recognition_config_digest()
                or any(protocol.get(k)!=v for k,v in _protocol_metadata(binding,fields).items())):
            raise ValueError(f'伴奏 {policy} 缺少协议 {expected} 或演唱扫弦识别配置不符')
    elif (protocol['version'] != PERFORMANCE_VERSION or 'vocal_strum_evidence' in binding
          or any(k in protocol for k in (KEY,'strum_evidence_digest','recognition_config_digest',
                                         'default_right_hand_policy_version'))
          or 'strum_evidence_digest' in plan or 'recognition_config_digest' in plan
          or is_vocal_right_hand(fields.get('default_right_hand_policy_version')) or is_vocal_right_hand(plan.get('policy_version'))
          or policy and plan.get('version') == 2 and
             (plan.get('policy_version') != right_hand_for(policy)
              or fields.get('default_right_hand_policy_version') != right_hand_for(policy))):
        raise ValueError('历史伴奏与默认右手协议不匹配')
    if protocol.get('digest') != _performance_digest(binding,fields):
        raise ValueError('默认右手动作、技巧或策略摘要不符')


def _replay_performance(binding, guitar, rebuilt, shared):
    from guitar_performance_actions import validate_effective_bindings
    protocol = binding.get('performance_protocol')
    actual = _performance_data(guitar)
    if protocol is None:
        if (actual or _performance_data(rebuilt) or 'performance_protocol' in binding
                or 'finger_policy_version' in binding.get('instrumental_evidence', {})):
            raise ValueError('旧版器乐绑定缺少默认右手重放记录')
        return
    _validate_protocol(binding,guitar,shared)
    fields = protocol['fields']
    plan = fields.get('default_right_hand_plan')
    if isinstance(plan, dict) and plan.get('version') == 1:
        # Stage 1 的夹具在准备后才附加动作。新版必须由来源独立产生全部字段。
        for key, value in fields.items():
            rebuilt.setdefault(key, deepcopy(value))
    elif not isinstance(plan, dict) or plan.get('version') != 2 or not set(PERFORMANCE_FIELDS[:6]) <= fields.keys():
        raise ValueError('默认右手计划版本或字段不完整')
    if _performance_digest(binding, _performance_data(rebuilt)) != protocol['digest']:
        raise ValueError('默认右手动作与来源重建结果不符')
    if fields:
        validate_effective_bindings(rebuilt)


def _bind_instrumental_evidence(project, binding, vocal_strum_evidence=None, strum_evidence=None):
    evidence = project.get('instrumental_arrangement_v2', {}).get('replay', {}).get('evidence')
    if evidence:
        binding['instrumental_evidence'] = deepcopy(evidence)
    if evidence and enabled(evidence) and uses_vocal_strum(evidence[KEY]):
        from vocal_guitar_strum_evidence import validate_evidence
        if uses_transcribed_strum(evidence[KEY]):
            from strum_transcription_evidence import validate_evidence as validate_full
            if isinstance(vocal_strum_evidence,tuple):
                strum_evidence,vocal_strum_evidence = vocal_strum_evidence
            validate_full(strum_evidence,project['shared_analysis'],vocal_strum_evidence,evidence)
            binding['strum_evidence'] = deepcopy(strum_evidence)
        validate_evidence(vocal_strum_evidence,project['shared_analysis'],evidence)
        binding['vocal_strum_evidence'] = deepcopy(vocal_strum_evidence)
    _bind_performance(project['arrangements']['guitar'], binding)


def _save_seed(project, repeat_plan, work, *, embed=False):
    payload = json.dumps([project, repeat_plan], ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')).encode()
    digest = hashlib.sha256(payload).hexdigest()
    if (embed or '可编辑工程' in Path(work).resolve().parts or
            project.get('accepted_vocal_project', {}).get('first_source_meter_correction')):
        # Projected first deliveries need the complete original grid for
        # check_delivery, including when the task lives in a staging tree.
        # An editable song directory may itself be the requested analysis
        # directory. Embed the immutable ledger instead of creating a cache there.
        return dict(format='embedded', seed=payload.decode(), sha256=digest)
    path = Path(work) / ('pre_harmony_' + digest + '.json')
    if path.is_file():
        if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError('吉他定稿前的来源文件已改变')
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            temporary = Path(temp.name)
            try:
                temp.write(payload)
            except BaseException:
                temp.close()
                temporary.unlink(missing_ok=True)
                raise
        try:
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
    return dict(path=str(path.resolve()), sha256=digest)


def require_v33_project(project):
    report = project.get('instrumental_arrangement_v2', {})
    evidence = report.get('replay', {}).get('evidence', {})
    ir = evidence.get('melody', {}).get('polyphonic_ir', {})
    if (report.get('voice_policy_version') != '3.2' or evidence.get('voice_policy_version') != '3.2'
            or report.get('accompaniment_policy_version') != '3.3'
            or evidence.get('accompaniment_policy_version') != '3.3'
            or ir.get('voice_policy_version') != '3.2'
            or ir.get('source_backend') != 'polyphonic_v3_ymt3'
            or not isinstance(ir.get('cache_sha256'), str) or not ir['cache_sha256'].strip()):
        raise ValueError('新曲需要声部策略 3.2、伴奏策略 3.3 和已绑定的 YourMT3+ 缓存')
    return ir


def require_project_policy(project, version):
    voice = voice_for(version)
    guitar = project.get('arrangements', {}).get('guitar', {})
    replay = guitar.get('instrumental_voice_replay')
    report = project.get('instrumental_arrangement_v2', {})
    evidence = report.get('replay', {}).get('evidence', {})
    if replay is not None:
        if not isinstance(replay,dict) or replay.get('instrumental_evidence') != evidence:
            raise ValueError('实印重放证据与编配不一致')
        _validate_protocol(replay,guitar,project.get('shared_analysis',{}))
    elif uses_vocal_strum(version) or guitar.get('default_right_hand_plan') or guitar.get('default_right_hand_policy_version'):
        raise ValueError(f'伴奏 {version} 声部 {voice} 缺少默认右手重放绑定')
    if uses_shared_plan(version):
        from accompaniment_plan_v38 import validate_snapshot
        validate_snapshot(evidence.get('accompaniment_v38'),project['accepted_vocal_project'],
                          protocol=performance_protocol_for(version))
        from accompaniment_analysis import SongClock
        from instrumental_entry_gate import instrument_sections
        plan = evidence['accompaniment_v38']['plan']
        expected = instrument_sections(dict(sections=plan['effective_sections']),SongClock(project['accepted_vocal_project']))
        def ranges(rows):
            return [(r['section_id'],r['kind'],r['start_tick'],r['end_tick']) for r in rows]
        if (plan['structure']!=project['shared_analysis'].get('sections',[]) or
                ranges(expected)!=ranges(evidence['melody']['polyphonic_ir']['sections'])):
            raise ValueError('源区段或生效器乐区段不符')
        if uses_precise_plan(version):
            planner = vocal_planner(right_hand_for(version))
            barriers,fixed_ticks = planner.protected_plucks(project)
            planner.verify_picking(guitar,evidence['accompaniment_v38'],evidence['gate'],
                                   SongClock(project['accepted_vocal_project']),protection=barriers,
                                   fixed_ticks=fixed_ticks,lead_voice=evidence['melody']['polyphonic_ir']['lead_voice'])
    if uses_v312_plan(version):
        from guitar_harmony_coverage import require_coverage

        require_coverage(project)
    if version == '3.3':
        return require_v33_project(project)
    from harmony_v2_guitar import _digest
    from instrumental_arrangement_v2 import _read_bound_evidence
    from instrumental_source_melody import fingerprint
    summary = guitar.get('instrumental_arrangement_v2', {})
    melody = evidence.get('melody', {})
    ir = melody.get('polyphonic_ir', {})
    if (any(item.get(KEY) != version for item in (report,evidence,summary))
            or any(item.get('voice_policy_version') != voice for item in (report,evidence,ir))
            or ir.get('source_backend') != 'polyphonic_v3_ymt3'
            or not isinstance(ir.get('cache_sha256'),str) or len(ir['cache_sha256']) != 64
            or any(c not in '0123456789abcdef' for c in ir['cache_sha256'])
            or melody.get('bindings',{}).get('cache',{}).get('cache_sha256') != ir['cache_sha256']):
        raise ValueError(f'新曲需要声部策略 {voice}、伴奏策略 {version} 和已绑定的 YourMT3+ 缓存')
    _read_bound_evidence(evidence, _digest(project['shared_analysis']['input_binding']))
    if uses_continuity(version) and (
            report.get('pure_strum_policy_version') != pure_strum_policy_for(version)
            or report.get('pure_strum_config_digest') != evidence.get('pure_strum_config_digest')
            or report.get('pure_strum_sections') != guitar.get('pure_strum_sections')):
        raise ValueError('器乐纯扫弦报告与演奏绑定不符')
    if (report.get('digest') != _digest({k:v for k,v in report.items() if k not in ('digest','replay')})
            or summary.get('digest') != report['digest']
            or report['evidence_digest'] != evidence['digest'] or summary['evidence_digest'] != evidence['digest']
            or report['melody_digest'] != melody['digest']
            or fingerprint({k:v for k,v in melody.items() if k!='digest'}) != melody['digest']):
        raise ValueError('器乐策略、原声事件或实印证据摘要不一致')
    if uses_transcribed_strum(version):
        from strum_effective_gate import FIELDS
        if (any(report.get(k)!=evidence[k] for k in FIELDS)
                or report.get('transcription_digest')!=replay['strum_evidence']['digest']):
            raise ValueError('报告与协议 4 的逐声证据或有效门控不同')
    ids = validate_motifs(ir)
    source = {n['event_id']:n for n in ir['lead_voice']}
    for rows, is_guitar in ((melody['notes'], False), (guitar['notes'], True)):
        seen = set()
        for n in rows:
            ident = n.get('polyphonic_event_id')
            if n.get('motif_id') or ident in ids:
                if (ident not in ids or ident in seen or n.get('verified_attack') is not True
                        or any(n.get(k)!=source[ident][k] for k in MOTIF_FIELDS)
                        or n.get('source_start_seconds')!=source[ident]['start_seconds']
                        or (is_guitar and (n.get('role')!='instrumental_melody'
                                           or n.get('source_attack_seconds')!=source[ident]['start_seconds']))
                        or (n['pitch_midi']-source[ident]['pitch_midi'])%12):
                    raise ValueError('吉他动机与原声证据不符')
                seen.add(ident)
        omitted = {d.get('polyphonic_event_id') for d in report.get('dropped_leads', ())} if is_guitar else set()
        if ids - seen - omitted:
            raise ValueError('有动机事件未进入编配且缺少舍弃原因')
    return ir


def finish_generated_guitar(project, source_dir, analysis_dir, repeat_plan=None, *,
                            accompaniment_policy_version=None, voice_policy_version=None):
    guitar = project.get('arrangements', {}).get('guitar')
    policy = accompaniment_policy_version
    prior = (guitar or {}).get('instrumental_voice_replay')
    if not has_selection(project) and prior and enabled(prior.get('instrumental_evidence',{})):
        original_policy = prior['instrumental_evidence'][KEY]
        if policy is not None and policy != original_policy:
            raise ValueError('不能重新标记已定稿的伴奏策略')
        policy = original_policy
        require_project_policy(project,policy)
        if uses_shared_plan(policy):
            replay_final_project(project['shared_analysis'],project['accepted_vocal_project'],guitar)
            return
    elif policy is None and not prior and guitar and not has_selection(project) and voice_policy_version is None:
        report_path = Path(source_dir).parent/'reports/polyphonic_transcription_report.json'
        if project.get('shared_analysis',{}).get('automatic_draft_request') and report_path.is_file():
            report = json.loads(report_path.read_bytes())
            policy = report.get(KEY)
            voice_policy_version = report.get('voice_policy_version')
        else:
            policy = os.environ.get('SMG_ACCOMPANIMENT_POLICY_VERSION')
            if not policy:
                policy = None if os.environ.get('SMG_VOICE_POLICY_VERSION')=='3.2' else CURRENT
    voice = voice_for(policy) if policy is not None else (voice_policy_version or '3.2')
    if voice_policy_version is not None and voice_policy_version!=voice:
        raise ValueError('指定的声部版本与伴奏策略不一致')
    if not guitar or has_selection(project):
        if policy:
            require_project_policy(project,policy)
        return
    # Only new-song deliveries need an immutable predecessor. Printing already
    # has one in its read-only input directory.
    predecessor = deepcopy(project) if not guitar.get('instrumental_voice_replay') else None
    vocal = prepare_default_instrumentals(
        project, source_dir=source_dir, repeat_plan=repeat_plan,
        bound_evidence=(prior or {}).get('instrumental_evidence') if policy is not None else None,
        offline_replay=bool(prior and enabled(prior.get('instrumental_evidence',{}))),
        vocal_strum_evidence=(prior or {}).get('vocal_strum_evidence'),
        ymt3_policy=os.environ.get('SMG_YOURMT3_POLICY', 'auto'),
        voice_policy_version=voice, accompaniment_policy_version=policy)
    if predecessor is not None and (project.get('instrumental_arrangement_v2') or guitar.get('guitar_voice_plan')
                                    or project['arrangements']['guitar'].get('default_right_hand_plan')):
        binding = _save_seed(predecessor, repeat_plan, analysis_dir,embed=uses_transcribed_strum(policy))
        binding['source_dir'] = str(Path(source_dir).resolve())
        evidence = replay_evidence(predecessor['shared_analysis'], predecessor['accepted_vocal_project'])
        if evidence is not None:
            binding['harmony_evidence'] = evidence
        _bind_instrumental_evidence(project, binding, vocal)
        project['arrangements']['guitar']['instrumental_voice_replay'] = binding
    if policy:
        require_project_policy(project,policy)


def rearrange_from_v38_observations(project):
    """Return a new protocol-6 project using the checked protocol-5 source measurements."""
    return _rearrange_from_observations(project,'3.8')


def rearrange_from_v39_observations(project):
    """Rebuild a checked protocol-6 project from the same saved measurements."""
    return _rebuild_checked_observations(project,'3.9','3.9')


def rearrange_from_v310_observations(project):
    """Use the original observations of a verified protocol 5, 6 or 7 project."""
    from accompaniment_plan_v310 import require_observations

    guitar = project['arrangements']['guitar']
    evidence = guitar.get('instrumental_voice_replay',{}).get('instrumental_evidence',{})
    version = evidence.get(KEY)
    if not uses_shared_plan(version) or version not in ('3.8','3.9','3.10'):
        raise ValueError('协议 7 离线重编需要已绑定的协议 5、6 或 7')
    require_observations(evidence.get('accompaniment_v38',{}).get('observations',{}))
    return _rebuild_checked_observations(project,version,'3.10')


def _rebuild_checked_observations(project,version,target):
    from accompaniment_policy import locked

    guitar = project['arrangements']['guitar']
    protocol_version = performance_protocol_for(target)
    if (has_selection(project) or guitar.get('selected_pattern_actions')
            or guitar.get('locked_note_ids') or guitar.get('manual_locked_note_ids')
            or guitar.get('configuration',{}).get('locked_note_ids')
            or any(locked(guitar,n) or n.get('manual') or n.get('reviewed') for n in guitar['notes'])):
        raise ValueError(f'已有人工锁定或手选，不能从观测重编协议 {protocol_version}')
    try:
        replay_final_project(project['shared_analysis'],project['accepted_vocal_project'],guitar)
    except (ValueError,KeyError,TypeError) as exc:
        raise ValueError(f'输入吉他工程与已绑定重放不符，不能从观测重编协议 {protocol_version}') from exc
    rebuilt = _rearrange_from_observations(project,version,target=target)
    new_guitar = rebuilt['arrangements']['guitar']
    protocol = guitar['instrumental_voice_replay']['performance_protocol']
    new_protocol = new_guitar['instrumental_voice_replay']['performance_protocol']
    if (protocol['digest']==new_protocol['digest'] and all(project[k]==rebuilt[k] for k in
            ('accepted_vocal_project','shared_analysis','harmony_v2','instrumental_arrangement_v2'))):
        # The independent rebuild proved the same publication. Retain its byte layout.
        return deepcopy(project)
    return rebuilt


def _rearrange_from_observations(project, version, *, target='3.9'):
    require_project_policy(project,version)
    prior = project['arrangements']['guitar']['instrumental_voice_replay']
    seed, route = json.loads(prior['seed'])
    if 'harmony_evidence' in prior:
        seed['shared_analysis'] = restore_evidence(seed['shared_analysis'],seed['accepted_vocal_project'],
                                                   prior['harmony_evidence'])
    if prior.get('print_reprojected'):
        from listening_meter_projection import project_score
        from listening_score_decisions import apply_decisions
        route = {**route,'instrumental_source_timeline':seed['accepted_vocal_project']['timing']['measure_timeline']}
        project_score(seed)
        apply_decisions(seed)
    evidence = prepare_default_instrumentals(seed,source_dir=None,repeat_plan=route,offline_replay=True,
                                              accompaniment_policy_version=target,
                                             observation_replay=prior['instrumental_evidence'],
                                             vocal_strum_evidence=prior['vocal_strum_evidence'],
                                             strum_evidence=prior['strum_evidence'])
    binding = dict(prior)
    _bind_instrumental_evidence(seed,binding,evidence)
    seed['arrangements']['guitar']['instrumental_voice_replay'] = binding
    require_project_policy(seed,target)
    return seed


def finish_generated_file(path, analysis_dir, *, voice_policy_version=None):
    from score_export import read_json, save_json
    project = read_json(path)
    if not project.get('arrangements', {}).get('guitar') or has_selection(project):
        return project
    route_path = path.parent / 'guitar/repeat_plan.json'
    route = read_json(route_path) if route_path.is_file() else None
    finish_generated_guitar(project, path.parent, analysis_dir, route,voice_policy_version=voice_policy_version)
    save_json(path, project)
    return project


def bind_print_voice(project, path, digest, route_path, *, harmony_evidence=None,
                     vocal_strum_evidence=None, reprojected=False, projected_seed=None):
    guitar = project['arrangements']['guitar']
    prior = guitar.get('instrumental_voice_replay')
    report = project['instrumental_arrangement_v2']
    acoustic = enabled(report) and uses_vocal_strum(report[KEY])
    full = None
    if uses_transcribed_strum(report.get(KEY)):
        if isinstance(vocal_strum_evidence,tuple):
            full,vocal_strum_evidence = vocal_strum_evidence
        if prior:
            if full is not None and prior.get('strum_evidence')!=full:
                raise ValueError('印谱逐声证据发生变化')
            full = prior.get('strum_evidence')
    if prior and enabled(prior.get('instrumental_evidence',{})):
        if prior['instrumental_evidence'][KEY] != report.get(KEY):
            raise ValueError('实印工程与原伴奏策略不同')
        if acoustic:
            from vocal_guitar_strum_evidence import validate_evidence
            if vocal_strum_evidence is None:
                vocal_strum_evidence = prior.get('vocal_strum_evidence')
            validate_evidence(vocal_strum_evidence,project['shared_analysis'],prior['instrumental_evidence'])
            saved = prior.get('performance_protocol',{})
            if (not isinstance(saved,dict) or prior.get('vocal_strum_evidence') != vocal_strum_evidence
                    or saved.get('version') != performance_protocol_for(report[KEY])
                    or uses_continuity(report[KEY]) and any(
                        saved.get(key) != prior['instrumental_evidence'].get(key)
                        for key in ('pure_strum_config_digest','pure_strum_policy_version'))
                    or saved.get('recognition_config_digest') != guitar['default_right_hand_plan']['recognition_config_digest']):
                raise ValueError('实印扫弦来源或识别配置与原工程不符')
        if not reprojected and prior['instrumental_evidence']['digest'] == report['evidence_digest']:
            if acoustic:
                require_project_policy(project,report[KEY])
            else:
                _bind_instrumental_evidence(project, prior)
            replay_final_project(project['shared_analysis'], project['accepted_vocal_project'], guitar)
            return
    if projected_seed is not None and uses_transcribed_strum(report.get(KEY)):
        seed,route = projected_seed
        binding = _save_seed(seed,route,None,embed=True)
        harmony = replay_evidence(seed['shared_analysis'],seed['accepted_vocal_project'])
        if harmony is not None:
            binding['harmony_evidence'] = harmony
        _bind_instrumental_evidence(project,binding,vocal_strum_evidence,full)
        guitar['instrumental_voice_replay'] = binding
        require_project_policy(project,report[KEY])
        return
    if harmony_evidence is None and is_current(project['shared_analysis']):
        original = json.loads(path.read_bytes())
        harmony_evidence = replay_evidence(project['shared_analysis'], original['accepted_vocal_project'])
    if (not acoustic and not (reprojected and enabled(report)) and harmony_evidence is None
            and 'instrumental_voice_replay' in guitar):
        if _performance_data(guitar):
            _bind_performance(guitar, guitar['instrumental_voice_replay'])
        return
    binding = dict(format='print_input', path=str(path), sha256=digest, source_dir=str(path.parent))
    if route_path.is_file():
        binding.update(route=str(route_path), route_sha256=hashlib.sha256(route_path.read_bytes()).hexdigest())
    if uses_transcribed_strum(report.get(KEY)):
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest()!=digest:
            raise ValueError('印谱来源摘要不符')
        binding = _save_seed(json.loads(raw),json.loads(route_path.read_bytes()) if route_path.is_file() else {},
                             path.parent,embed=True)
        binding.update(print_reprojected=True,source_dir=str(path.parent))
    if harmony_evidence is not None:
        binding['harmony_evidence'] = harmony_evidence
    _bind_instrumental_evidence(project, binding, vocal_strum_evidence, full)
    guitar['instrumental_voice_replay'] = binding
    if acoustic:
        require_project_policy(project,report[KEY])


def verify_generated_voice(shared, vocal, guitar, ancestors):
    return replay_final_project(shared, vocal, guitar, ancestors)[1]


def _replay_path(value):
    """按本机工程位置打开跨平台印谱来源，保留原记录及逐文件摘要检查。"""
    from workspace_location import local_path
    path = local_path(value)
    if path.is_absolute():
        return path
    remote = PurePosixPath(value)
    workspace = Path(__file__).resolve().parents[2]
    if remote.is_absolute() and '可编辑工程' in remote.parts:
        index = remote.parts.index('可编辑工程')
        if remote.parts[index - 1] == workspace.name:
            library = workspace / '可编辑工程'
            candidate = library.joinpath(*remote.parts[index + 1:])
            if '..' in remote.parts or not candidate.resolve().is_relative_to(library.resolve()):
                raise ValueError('印谱来源不能越出可编辑工程目录')
            return candidate
    return path


def _restore_field_order(value, layout):
    """来源种子按键名排序。值已逐字段验过，仅按实印工程的键序输出重算值。"""
    if isinstance(value,dict) and isinstance(layout,dict) and value.keys()==layout.keys():
        return {k:_restore_field_order(value[k],layout[k]) for k in layout}
    if isinstance(value,list) and isinstance(layout,list) and len(value)==len(layout):
        return [_restore_field_order(v,b) for v,b in zip(value,layout)]
    return value


def replay_final_project(shared, vocal, guitar, ancestors=(), check_predecessor=None, *, upgrade_accompaniment=False):
    from guitar_voice_reduction import require_voice_plan
    from harmony_v2_guitar import _digest
    binding = guitar['instrumental_voice_replay']
    evidence = binding.get('instrumental_evidence')
    version = evidence.get(KEY) if evidence and enabled(evidence) else None
    acoustic = version is not None and uses_vocal_strum(version)
    if (acoustic or 'vocal_strum_evidence' in binding
            or is_vocal_right_hand(guitar.get('default_right_hand_policy_version'))):
        _validate_protocol(binding,guitar,shared)
        if not acoustic or upgrade_accompaniment:
            raise ValueError('不能降级演唱扫弦重放策略')
    embedded = binding.get('format') == 'embedded'
    identity = binding['sha256'] if embedded else str(_replay_path(binding['path']).resolve())
    if identity in ancestors or len(ancestors) >= 64:
        raise ValueError('器乐定稿来源循环或过长')
    data = binding['seed'].encode() if embedded else Path(identity).read_bytes()
    if hashlib.sha256(data).hexdigest() != binding['sha256']:
        raise ValueError('器乐定稿前的声部计划来源摘要不符')
    printed = binding.get('format') == 'print_input'
    if printed:
        original, route = json.loads(data), {}
        if binding.get('route'):
            raw = _replay_path(binding['route']).read_bytes()
            if hashlib.sha256(raw).hexdigest() != binding['route_sha256']:
                raise ValueError('原印谱路线与绑定的来源摘要不符')
            route = json.loads(raw)
    else:
        original, route = json.loads(data)
    if check_predecessor is not None:
        check_predecessor(original)
    harmony_evidence = binding.get('harmony_evidence')
    if harmony_evidence is not None:
        # The seed's exact bytes were verified above. Reuse its accepted guitar
        # prototype without re-running its historical acoustic extraction.
        original['shared_analysis'] = restore_evidence(original['shared_analysis'],
                                                       original['accepted_vocal_project'], harmony_evidence)
        result = {'valid': True, 'scope': 'arm4_bound_predecessor'}
    else:
        if is_current(shared) or is_current(original['shared_analysis']):
            raise ValueError('Arm 4 器乐定稿缺少原拍轴和声重放记录')
        if acoustic:
            # 已验原工程 SHA-256。重放只使用其中的声部原型，不读取旧缩编的外部音轨或缓存。
            result = {'valid': True, 'scope': 'bound_predecessor'}
        else:
            result = require_voice_plan(original['shared_analysis'], original['accepted_vocal_project'],
                                        original['arrangements']['guitar'], (*ancestors, identity))
    if printed or uses_transcribed_strum(version) and binding.get('print_reprojected'):
        from listening_meter_projection import project_score
        from listening_score_decisions import apply_decisions
        route = {**route, 'instrumental_source_timeline':
                 original['accepted_vocal_project']['timing'].get('measure_timeline', [])}
        project_score(original)
        apply_decisions(original)
    summary = guitar.get('instrumental_arrangement_v2', {})
    if (evidence is None and (summary.get('evidence_digest') or guitar.get('pure_strum_sections'))
            or evidence is not None and evidence.get('digest') != summary.get('evidence_digest')):
        raise ValueError('吉他器乐定稿的离线材料绑定不符')
    if summary.get('pure_strum_policy_version') and (
            not evidence or summary['pure_strum_policy_version'] != evidence.get('pure_strum_policy_version')
            or 'pure_strum_sections' not in guitar):
        raise ValueError('默认右手缺少器乐纯扫弦策略或替换清单')
    legacy = 'performance_protocol' not in binding
    protocol = binding.get('performance_protocol')
    fields = protocol.get('fields') if isinstance(protocol,dict) else None
    plan = fields.get('default_right_hand_plan') if isinstance(fields,dict) else None
    stage_one = isinstance(plan,dict) and plan.get('version') == 1
    if isinstance(plan, dict) and plan.get('version') == 2 and evidence is not None:
        if not (summary.get('technique_policy_version') == evidence.get('technique_policy_version')
                == plan.get('technique_policy_version')):
            raise ValueError('器乐技巧策略与离线重放记录不符')
    restart = ({'reentry_sections':{r['section_id'] for r in plan.get('interlude_transitions',())}}
               if uses_precise_plan(version) else {})
    if uses_v311_plan(version):
        restart['bound_spacing'] = (plan.get('picking_spacing_omissions', []), fields['instrumental_techniques'])
    prepare_default_instrumentals(original, source_dir=None if uses_transcribed_strum(version) else str(_replay_path(binding['source_dir'])), repeat_plan=route,
                                  strum_evidence=binding.get('strum_evidence'),
                                  accompaniment_policy_version='3.3' if upgrade_accompaniment else version,
                                  vocal_strum_evidence=binding.get('vocal_strum_evidence'),
                                  frozen_performance=freeze(guitar) if upgrade_accompaniment else None,
                                  bound_evidence=evidence, legacy_fingering=legacy,
                                  legacy_right_hand=legacy or stage_one, offline_replay=not (legacy or stage_one),**restart)
    rebuilt = original['arrangements']['guitar']
    if upgrade_accompaniment:
        if not evidence or evidence.get('voice_policy_version') != '3.2':
            raise ValueError('缺少原始 3.2 声部证据')
        new_binding = deepcopy(binding)
        _bind_instrumental_evidence(original, new_binding)
        rebuilt['instrumental_voice_replay'] = new_binding
        replay_final_project(shared, vocal, rebuilt)
        return original, dict(result, instrumental_arrangement_replayed=True)
    _replay_performance(binding, guitar, rebuilt, shared)
    fields = ('notes', 'attack_events', 'hand_positions', 'guitar_voice_plan',
              'guitar_voice_preservation', 'instrumental_arrangement_v2',
              'configuration', 'readable_harmony', 'fingering_diagrams', 'approved_guide_changes',
              'locked_note_ids','manual_locked_note_ids','applied_picking_reviews','selected_pattern_actions',
              'natural_release_notation','pedal','grip_fingerings','finger_barres', *PERFORMANCE_FIELDS)
    if uses_precise_plan(version):
        fields += ('initial_companion_register_protection','notation_regions')
    if (_digest([original['shared_analysis'], original['accepted_vocal_project']]) != _digest([shared, vocal])
            or any(_digest(rebuilt.get(k)) != _digest(guitar.get(k)) for k in fields)):
        raise ValueError('器乐定稿与已绑定来源的重放结果不符')
    if embedded:
        for key in ('notes','attack_events',*PERFORMANCE_FIELDS):
            if key in rebuilt and key in guitar:
                rebuilt[key] = _restore_field_order(rebuilt[key],guitar[key])
    return original, {**result, 'instrumental_arrangement_replayed': True}
