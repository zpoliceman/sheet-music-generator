"""Bind a fresh guitar edition to the exact pre-harmony project for voice-plan replay."""
from copy import deepcopy
from accompaniment_policy import freeze
import hashlib
import json
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile

from harmonic_drum_adaptive import is_current, replay_evidence, restore_evidence
from instrumental_rhythm_v2 import prepare_default_instrumentals


PERFORMANCE_VERSION = 1
PERFORMANCE_FIELDS = ('default_right_hand_plan', 'default_pattern_actions', 'instrumental_techniques',
                      'pure_strum_sections', 'default_right_hand_policy_version',
                      'default_right_hand_config_digest', 'right_hand_policy_version', 'right_hand_config_digest')


def _performance_data(guitar):
    return {key: guitar[key] for key in PERFORMANCE_FIELDS if key in guitar}


def _performance_digest(binding, fields):
    from harmony_v2_guitar import _digest
    return _digest([PERFORMANCE_VERSION, binding['sha256'], binding.get('route_sha256'),
                    binding.get('instrumental_evidence', {}).get('digest'), fields])


def _bind_performance(guitar, binding):
    from guitar_performance_actions import validate_effective_bindings
    fields = _performance_data(guitar)
    if fields:
        validate_effective_bindings(guitar)
    binding['performance_protocol'] = dict(version=PERFORMANCE_VERSION, fields=deepcopy(fields),
                                           digest=_performance_digest(binding, fields))


def _replay_performance(binding, guitar, rebuilt):
    from guitar_performance_actions import validate_effective_bindings
    protocol = binding.get('performance_protocol')
    actual = _performance_data(guitar)
    if protocol is None:
        if (actual or _performance_data(rebuilt) or 'performance_protocol' in binding
                or 'finger_policy_version' in binding.get('instrumental_evidence', {})):
            raise ValueError('旧版器乐绑定缺少默认右手重放记录')
        return
    if not isinstance(protocol, dict):
        raise ValueError('默认右手重放记录无效')
    fields = protocol.get('fields')
    if (protocol.get('version') != PERFORMANCE_VERSION or not isinstance(fields, dict)
            or protocol.get('digest') != _performance_digest(binding, fields)
            or protocol['digest'] != _performance_digest(binding, actual)):
        raise ValueError('默认右手重放版本、动作、技巧或策略摘要不符')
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


def _bind_instrumental_evidence(project, binding):
    evidence = project.get('instrumental_arrangement_v2', {}).get('replay', {}).get('evidence')
    if evidence:
        binding['instrumental_evidence'] = deepcopy(evidence)
    _bind_performance(project['arrangements']['guitar'], binding)


def _save_seed(project, repeat_plan, work):
    payload = json.dumps([project, repeat_plan], ensure_ascii=False, sort_keys=True,
                         separators=(',', ':')).encode()
    digest = hashlib.sha256(payload).hexdigest()
    if ('可编辑工程' in Path(work).resolve().parts or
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


def finish_generated_guitar(project, source_dir, analysis_dir, repeat_plan=None):
    guitar = project.get('arrangements', {}).get('guitar')
    if not guitar or project.get('right_hand_selection'):
        return
    # Only new-song deliveries need an immutable predecessor. Printing already
    # has one in its read-only input directory.
    predecessor = deepcopy(project) if not guitar.get('instrumental_voice_replay') else None
    import os
    prepare_default_instrumentals(project, source_dir=source_dir, repeat_plan=repeat_plan,
                                  ymt3_policy=os.environ.get('SMG_YOURMT3_POLICY','auto'))
    if predecessor is not None and (project.get('instrumental_arrangement_v2') or guitar.get('guitar_voice_plan')
                                    or project['arrangements']['guitar'].get('default_right_hand_plan')):
        binding = _save_seed(predecessor, repeat_plan, analysis_dir)
        binding['source_dir'] = str(Path(source_dir).resolve())
        evidence = replay_evidence(predecessor['shared_analysis'], predecessor['accepted_vocal_project'])
        if evidence is not None:
            binding['harmony_evidence'] = evidence
        _bind_instrumental_evidence(project, binding)
        project['arrangements']['guitar']['instrumental_voice_replay'] = binding


def finish_generated_file(path, analysis_dir):
    from score_export import read_json, save_json
    project = read_json(path)
    if not project.get('arrangements', {}).get('guitar') or project.get('right_hand_selection'):
        return project
    route_path = path.parent / 'guitar/repeat_plan.json'
    route = read_json(route_path) if route_path.is_file() else None
    finish_generated_guitar(project, path.parent, analysis_dir, route)
    save_json(path, project)
    return project


def bind_print_voice(project, path, digest, route_path, *, harmony_evidence=None):
    guitar = project['arrangements']['guitar']
    prior = guitar.get('instrumental_voice_replay')
    if prior and prior.get('instrumental_evidence', {}).get('accompaniment_policy_version') == '3.3':
        if (prior['instrumental_evidence']['digest'] ==
                project['instrumental_arrangement_v2']['evidence_digest']):
            _bind_instrumental_evidence(project, prior)
            replay_final_project(project['shared_analysis'], project['accepted_vocal_project'], guitar)
            return
    if harmony_evidence is None and is_current(project['shared_analysis']):
        original = json.loads(path.read_bytes())
        harmony_evidence = replay_evidence(project['shared_analysis'], original['accepted_vocal_project'])
    if harmony_evidence is None and 'instrumental_voice_replay' in guitar:
        if _performance_data(guitar):
            _bind_performance(guitar, guitar['instrumental_voice_replay'])
        return
    binding = dict(format='print_input', path=str(path), sha256=digest, source_dir=str(path.parent))
    if route_path.is_file():
        binding.update(route=str(route_path), route_sha256=hashlib.sha256(route_path.read_bytes()).hexdigest())
    if harmony_evidence is not None:
        binding['harmony_evidence'] = harmony_evidence
    _bind_instrumental_evidence(project, binding)
    guitar['instrumental_voice_replay'] = binding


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


def replay_final_project(shared, vocal, guitar, ancestors=(), check_predecessor=None, *, upgrade_accompaniment=False):
    from guitar_voice_reduction import require_voice_plan
    from harmony_v2_guitar import _digest
    binding = guitar['instrumental_voice_replay']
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
        result = require_voice_plan(original['shared_analysis'], original['accepted_vocal_project'],
                                    original['arrangements']['guitar'], (*ancestors, identity))
    if printed:
        from listening_meter_projection import project_score
        from listening_score_decisions import apply_decisions
        route = {**route, 'instrumental_source_timeline':
                 original['accepted_vocal_project']['timing'].get('measure_timeline', [])}
        project_score(original)
        apply_decisions(original)
    evidence = binding.get('instrumental_evidence')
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
    prepare_default_instrumentals(original, source_dir=str(_replay_path(binding['source_dir'])), repeat_plan=route,
                                  accompaniment_policy_version='3.3' if upgrade_accompaniment else None,
                                  frozen_performance=freeze(guitar) if upgrade_accompaniment else None,
                                  bound_evidence=evidence, legacy_fingering=legacy,
                                  legacy_right_hand=legacy or stage_one, offline_replay=not (legacy or stage_one))
    rebuilt = original['arrangements']['guitar']
    if upgrade_accompaniment:
        if not evidence or evidence.get('voice_policy_version') != '3.2':
            raise ValueError('缺少原始 3.2 声部证据')
        new_binding = deepcopy(binding)
        _bind_instrumental_evidence(original, new_binding)
        rebuilt['instrumental_voice_replay'] = new_binding
        replay_final_project(shared, vocal, rebuilt)
        return original, dict(result, instrumental_arrangement_replayed=True)
    _replay_performance(binding, guitar, rebuilt)
    fields = ('notes', 'attack_events', 'hand_positions', 'guitar_voice_plan',
              'guitar_voice_preservation', 'instrumental_arrangement_v2',
              'configuration', 'readable_harmony', 'fingering_diagrams', 'approved_guide_changes',
              'locked_note_ids','manual_locked_note_ids','applied_picking_reviews','selected_pattern_actions',
              'natural_release_notation','pedal','grip_fingerings','finger_barres', *PERFORMANCE_FIELDS)
    if (_digest([original['shared_analysis'], original['accepted_vocal_project']]) != _digest([shared, vocal])
            or any(_digest(rebuilt.get(k)) != _digest(guitar.get(k)) for k in fields)):
        raise ValueError('器乐定稿与已绑定来源的重放结果不符')
    return original, {**result, 'instrumental_arrangement_replayed': True}
