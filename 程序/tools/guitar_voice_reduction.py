"""Source-bound musical roles for newly generated, single-guitar instrumentals.
Existing scores without the explicit requirement retain their original policy.
"""
from pathlib import Path
from copy import deepcopy
from functools import lru_cache
import json
import numpy as np
from score_export import read_json,save_json,sha256
from guitar_articulation_plan import POLICY,articulation_policy,instrumental_scopes,fingerprint,derive,verify_realizations

CONTEXT_POLICY={'version':1,'pitch_onset_threshold':.48,'envelope_rise':1.18,
                'envelope_preceding_frames':3,'envelope_following_frames':3,
                'minimum_note_activation':.2,'minimum_relative_spectral_level':.035,
                'scope':['intro','interlude','outro'],'manual_approval_claimed':False,
                'correlated_tracks_are_independent_votes':False}

def pitch_attack(tracks, pitch, second):
    if not 21<=pitch<=108 or second is None:return {'supported':False,'status':'outside_observed_pitch_or_time'}
    observations=[];column=pitch-21
    for track in tracks:
        times=track['times'];hop=float(np.median(np.diff(times)))
        indices=np.flatnonzero(abs(times-second)<=hop*1.6)
        if not len(indices):continue
        i=int(indices[np.argmax(track['onset'][indices,column])]);envelope=track['spectral'][:,column]
        # A quieter reattack need not exceed the previous attack's absolute peak.
        # Compare its onset-following growth with the immediately preceding trough.
        prior=float(np.min(envelope[max(0,i-CONTEXT_POLICY['envelope_preceding_frames']):max(1,i)]))
        level=float(np.max(envelope[i:min(len(times),i+CONTEXT_POLICY['envelope_following_frames'])]))
        onset=float(track['onset'][i,column]);note_level=float(np.max(track['note'][i:min(len(times),i+3),column]))
        if 'spectral_reference' not in track:
            track['spectral_reference']=float(np.percentile(track['spectral'].max(axis=1),95))
        audible=level>=CONTEXT_POLICY['minimum_relative_spectral_level']*max(1e-8,track['spectral_reference'])
        local=onset>=float(track['onset'][max(0,i-1),column]) and onset>float(track['onset'][min(len(times)-1,i+1),column])
        supported=onset>=CONTEXT_POLICY['pitch_onset_threshold'] and level>CONTEXT_POLICY['envelope_rise']*max(1e-8,prior) and local and audible and note_level>=CONTEXT_POLICY['minimum_note_activation']
        observations.append({'source':track['source'],'supported':bool(supported),'peak_seconds':float(times[i]),
             'frame_seconds':hop,'onset_activation':onset,'spectral_level':level,'preceding_spectral_peak':prior,
             'local_onset_peak':bool(local),'note_activation':note_level,'spectral_audible':bool(audible),'evidence_path':track['path'],'evidence_sha256':track['sha256']})
    if not observations:return {'supported':False,'status':'no_pitch_observation'}
    # Several related stems never become independent votes.
    chosen=max(observations,key=lambda o:(o['supported'],o['onset_activation']))
    return {**chosen,'status':'independent_pitch_attack_supported' if chosen['supported'] else 'pitch_reattack_unresolved',
            'observations':observations}

def prepare_context(shared,vocal,folder):
    from instrumental_source_melody import track_evidence,runtime,POLICY as SOURCE_POLICY
    runtime()
    folder=Path(folder);tracks=[]
    for name in SOURCE_POLICY['sources']:
        source=shared['input_binding']['sources'].get(name)
        if source is not None:tracks.append(track_evidence(name,source,folder/'instrumental_source'))
    if shared.get('instrumental_melody') and not tracks:raise ValueError('吉他缩编缺少可重放的器乐原声证据。')
    return {'policy':deepcopy(CONTEXT_POLICY),'tracks':tracks,'folder':str((folder/'guitar_voice').resolve())}

def role_records(shared,notes,core_ids,locked):
    melody={n['id']:n for n in shared.get('instrumental_melody',[])};harmony={h['id']:h for h in shared['harmony']};rows=[]
    for n in notes:
        chord=harmony.get(n.get('chord_id'),{});source=melody.get(n.get('source_melody_id'),{})
        role='manual_locked' if n['id'] in locked else 'selected_primary_line' if n['id'] in core_ids else 'functional_bass' if n['role']=='bass' else 'harmonic_filling'
        rows.append({'id':n['id'],'role':role,'raw_role':n['role'],'pitch_midi':n['pitch_midi'],
            'source_melody_id':n.get('source_melody_id'),'section_id':n.get('source_backbone_section_id'),
            'harmonic_bass_pc':chord.get('bass_pc'),'pitch_matches_harmonic_bass':n['pitch_midi']%12==chord.get('bass_pc'),
            'pitch_origin':'source_selected_contour' if n['id'] in core_ids else 'generated_chord_voicing',
            'attack_origin':n.get('onset_origin','selected_source_note'),
            'duration_origin':'source_selected_interval' if n['id'] in core_ids else 'arranged_duration_not_measured_note_release',
            'source_activation':source.get('activation'),'source_is_manual_approval':False})
    return rows

def apply_plan(shared,vocal,arrangement,context,recipe):
    from guitar_instrumental_register import editable_notes
    result=deepcopy(arrangement);notes=result['notes'];core={n['id'] for n in notes if n.get('source_request_pitch_midi') is not None}
    source_phrase_version = recipe.get('source_phrase_version', 0)
    if source_phrase_version not in (0, 1) or result['configuration'].get('instrumental_source_phrase_version', 0) != source_phrase_version:
        raise ValueError('初次逻辑乐句策略与来源配方不一致。')
    entry_version = recipe.get('vocal_entry_handover_version', 0)
    if type(entry_version) is not int or entry_version not in (0, 1, 2) or result['configuration'].get('vocal_entry_handover_version', 0) != entry_version:
        raise ValueError('初次唱段低音交接策略与来源配方不一致。')
    locked=set(result.get('initial_companion_register_protection',{}).get('pitch_locks',{}))
    roles=role_records(shared,notes,core,locked);attacks={}
    for n in notes:
        if n['id'] in core or n['id'] in locked or n['role'] not in ('bass','harmony'):continue
        if any(c['id'] in core and c['pitch_midi']==n['pitch_midi'] and c['start_tick']<n['end_tick'] and n['start_tick']<c['end_tick'] for c in notes):
            attacks[n['id']]=pitch_attack(context['tracks'],n['pitch_midi'],n.get('source_attack_seconds'))
    version=recipe.get('articulation_policy_version',1)
    if result['configuration'].get('guitar_articulation_policy_version',1)!=version:
        raise ValueError('首次吉他持续／重拨策略与来源配方不一致。')
    projected,plan=derive(notes,core,locked,attacks,articulation_policy(version),
                          instrumental_scopes(shared) if version==2 else None)
    evidence=[{k:deepcopy(t[k]) for k in ('source','binding','path','sha256')} for t in context['tracks']]
    snapshot={'version':1,'shared':deepcopy(shared),'vocal':deepcopy(vocal),'recipe':deepcopy(recipe),
              'arrangement':deepcopy(arrangement),'context_policy':deepcopy(CONTEXT_POLICY),'evidence':evidence}
    folder=Path(context['folder']);folder.mkdir(parents=True,exist_ok=True)
    path=folder/('source_'+fingerprint(snapshot)[:24]+'.json')
    if path.exists() and read_json(path)!=json.loads(json.dumps(snapshot,ensure_ascii=False)):raise ValueError('吉他缩编来源不能覆盖。')
    if not path.exists():save_json(path,snapshot)
    result['notes']=projected
    result['guitar_voice_plan']={'version':1,'source_path':str(path.resolve()),'source_sha256':sha256(path),
        'context_policy':deepcopy(CONTEXT_POLICY),'roles':roles,'articulation':plan,
        'source_vocal_unchanged':True,'shared_harmony_unchanged':True,'normal_publication_allowed':False}
    if source_phrase_version:
        result['guitar_voice_plan']['source_phrase_version'] = source_phrase_version
    if entry_version:
        result['guitar_voice_plan']['vocal_entry_handover_version'] = entry_version
    result['configuration']['guitar_voice_reduction_version']=1
    result['configuration']['instrumental_clarity_voice_guard_version']=1
    attacks_left={n['start_tick'] for n in projected}
    original_attacks={n['start_tick'] for n in notes}
    result['attack_events']=[e for e in result.get('attack_events',[]) if e['start_tick'] not in original_attacks or e['start_tick'] in attacks_left]
    return result

def _tracks(snapshot):
    tracks=[]
    for item in snapshot['evidence']:
        path=Path(item['path']);meta=read_json(path.with_suffix('.json'))
        if sha256(path)!=item['sha256'] or meta['binding']!=item['binding'] or meta['npz_sha256']!=item['sha256']:
            raise ValueError('吉他缩编的原声多音证据已变化。')
        with np.load(path,allow_pickle=False) as stored:arrays={k:stored[k].copy() for k in stored.files}
        if any(arrays[k].shape!=(len(arrays['times']),88) or not np.isfinite(arrays[k]).all() for k in ('note','onset','spectral')):
            raise ValueError('吉他缩编音高观察包含非法数值或维度。')
        tracks.append({**arrays,**item})
    return tracks

@lru_cache(maxsize=6)
def _replay(path,digest):
    snapshot=read_json(path)
    if snapshot['context_policy']!=CONTEXT_POLICY:raise ValueError('未知吉他音乐角色策略。')
    from guitar_phrase_voicing import initial_guitar_requests
    from guitar_instrumental_register import editable_notes
    recipe=snapshot['recipe'];shared=snapshot['shared'];vocal=snapshot['vocal']
    raw,_=initial_guitar_requests(shared,vocal,recipe['capo'],fixed_capo=recipe['fixed_capo'],
                                 articulation_policy_version=recipe.get('articulation_policy_version',1),
                                 source_phrase_version=recipe.get('source_phrase_version',0),
                                 vocal_entry_handover_version=recipe.get('vocal_entry_handover_version',0),
                                 companion_voicing_version=recipe.get('companion_voicing_version',2),
                                 local_filling=recipe.get('local_filling'))
    identities=editable_notes(shared,raw);raw['notes']=[n for n in raw['notes'] if n['id'] in identities]
    raw=json.loads(json.dumps(raw,ensure_ascii=False))
    if raw!=snapshot['arrangement']:raise ValueError('吉他缩编原型不能由来源和固定配方重建。')
    # Original source melody is selected before physical guitar voicing.
    from instrumental_source_melody import build_source_plan
    if snapshot['evidence']:
        source,_=build_source_plan(shared,vocal,Path(snapshot['evidence'][0]['path']).parent,read_only=True)
        lookup={n['id']:n for n in source['notes']}
        for n in shared.get('instrumental_melody',[]):
            if n['id'] not in lookup or any(n.get(k)!=lookup[n['id']].get(k) for k in ('pitch_midi','start_tick','end_tick','source_start_seconds','source_end_seconds')):
                raise ValueError('吉他骨干不能从原声来源重建。')
    core={n['id'] for n in raw['notes'] if n.get('source_request_pitch_midi') is not None}
    locked=set(raw.get('initial_companion_register_protection',{}).get('pitch_locks',{}));tracks=_tracks(snapshot);attacks={}
    for n in raw['notes']:
        if n['id'] in core or n['id'] in locked or n['role'] not in ('bass','harmony'):continue
        if any(c['id'] in core and c['pitch_midi']==n['pitch_midi'] and c['start_tick']<n['end_tick'] and n['start_tick']<c['end_tick'] for c in raw['notes']):
            attacks[n['id']]=pitch_attack(tracks,n['pitch_midi'],n.get('source_attack_seconds'))
    version=recipe.get('articulation_policy_version',1)
    projected,plan=derive(raw['notes'],core,locked,attacks,articulation_policy(version),
                          instrumental_scopes(shared) if version==2 else None)
    from guitar_instrumental_register import prepare_instrumental_register
    initial=deepcopy(raw);initial['notes']=projected
    if recipe.get('source_phrase_version', 0):
        initial['guitar_voice_plan'] = {'source_path': str(path), 'source_sha256': digest,
            'source_phrase_version': recipe['source_phrase_version'], 'articulation': deepcopy(plan)}
        if recipe.get('vocal_entry_handover_version', 0):
            initial['guitar_voice_plan']['vocal_entry_handover_version'] = recipe['vocal_entry_handover_version']
    prepared=prepare_instrumental_register(shared,vocal,initial)
    initial_register={n['id']:n['pitch_midi'] for n in prepared['notes'] if n.get('source_request_pitch_midi') is not None}
    if sha256(path)!=digest:raise ValueError('吉他缩编来源在重放中改变。')
    return {'articulation':plan,'roles':role_records(shared,raw['notes'],core,locked),'initial_register_pitches':initial_register}

def bind_preserved_voice(project, source, digest):
    """A vocal-only rewrite keeps its instrumental parent as independently checked proof."""
    guitar=project['arrangements']['guitar']
    if guitar.get('guitar_voice_plan'):
        guitar['guitar_voice_preservation']={'version':1,'scope':'vocal_patterns_only',
            'source_project':str(Path(source).resolve()),'source_sha256':digest}


def require_voice_plan(shared,vocal,guitar,_ancestors=()):
    if guitar.get('instrumental_voice_replay'):
        from instrumental_finalization_v2 import verify_generated_voice
        return verify_generated_voice(shared, vocal, guitar, _ancestors)
    info=guitar.get('guitar_voice_plan');required=shared.get('guitar_voice_plan_requirement')
    present=guitar.get('configuration',{}).get('guitar_voice_reduction_version') or any(n.get('voice_reduction_version') for n in guitar.get('notes',[])) or guitar.get('guitar_voice_entry_handover') or guitar.get('initial_phrase_register_preparation',{}).get('version')==3 or guitar.get('configuration',{}).get('vocal_entry_handover_version') or guitar.get('vocal_entry_prototype_source') or any(row.get('vocal_entry_handover_version') for row in guitar.get('continuous_boundary_releases',[]))
    if not info:
        if required or present:raise ValueError('新吉他缩编计划缺失，不能降级旧规则。')
        return {'valid':True,'scope':'legacy_voice_policy_retained'}
    if info.get('version')!=1 or info.get('context_policy')!=CONTEXT_POLICY or info.get('normal_publication_allowed') is not False:
        raise ValueError('吉他缩编计划版本或规则无效。')
    if guitar.get('configuration',{}).get('guitar_articulation_policy_version',1)!=info.get('articulation',{}).get('version'):
        raise ValueError('吉他持续／重拨策略配置与绑定计划不一致。')
    path=Path(info['source_path'])
    if sha256(path)!=info['source_sha256']:raise ValueError('吉他缩编来源摘要变化。')
    snapshot=read_json(path)
    if any(guitar.get(field) != snapshot['arrangement'].get(field)
           for field in ('local_filling_omission','local_filling_edits')):
        raise ValueError('当前谱与绑定来源记录的局部减音不同。')
    decision = guitar.get('initial_joint_feasibility', {})
    if decision.get('version') == 2:
        from guitar_local_filling import MAX_EDITS
        edits = snapshot['recipe'].get('local_filling') or []
        if (decision.get('applied_edits') != edits or len(edits) > MAX_EDITS
                or decision.get('maximum_local_edits') != MAX_EDITS
                or decision.get('selected_initial_capo') != guitar['configuration']['capo_fret']):
            raise ValueError('夹位选择记录与本谱实际使用的夹位或伴奏音改动不同。')
    source_phrase_version = info.get('source_phrase_version', 0)
    if (source_phrase_version not in (0, 1)
            or guitar.get('configuration', {}).get('instrumental_source_phrase_version', 0) != source_phrase_version
            or snapshot['recipe'].get('source_phrase_version', 0) != source_phrase_version):
        raise ValueError('吉他原始逻辑乐句版本与绑定来源不一致。')
    entry_version = info.get('vocal_entry_handover_version', 0)
    if (type(entry_version) is not int or entry_version not in (0, 1, 2)
            or guitar.get('configuration', {}).get('vocal_entry_handover_version', 0) != entry_version
            or snapshot['recipe'].get('vocal_entry_handover_version', 0) != entry_version):
        raise ValueError('吉他初次唱段低音交接版本与绑定来源不一致。')
    if (guitar.get('vocal_entry_prototype_source') != snapshot['arrangement'].get('vocal_entry_prototype_source')
            or bool(guitar.get('vocal_entry_prototype_source')) != bool(entry_version)):
        raise ValueError('吉他初次唱段自动低音原型缺失或变化。')
    if snapshot['shared']['input_binding']!=shared['input_binding'] or fingerprint(snapshot['vocal'])!=fingerprint(json.loads(json.dumps(vocal,ensure_ascii=False))):
        raise ValueError('吉他缩编与当前人声／原声来源不符。')
    from instrumental_source_melody import ROOT,MODEL_REL
    for item in snapshot['evidence']:
        if sha256(item['path'])!=item['sha256']:raise ValueError('吉他缩编证据依赖已变化。')
        meta=read_json(Path(item['path']).with_suffix('.json'))
        source=snapshot['shared']['input_binding']['sources'][item['source']]
        if (meta['binding']!=item['binding'] or meta['npz_sha256']!=item['sha256'] or
                sha256(source['path'])!=item['binding']['source_sha256'] or
                sha256(ROOT/MODEL_REL)!=item['binding']['model_sha256']):
            raise ValueError('吉他缩编模型、原声或证据说明已变化。')
    replay=_replay(str(path.resolve()),info['source_sha256'])
    if replay['articulation']!=info['articulation'] or replay['roles']!=info['roles'] or replay['initial_register_pitches']!=info.get('initial_register_pitches'):
        raise ValueError('吉他音乐角色与持续／重拨计划不能重建。')
    actual_pitches={n['id']:n['pitch_midi'] for n in guitar['notes']}
    if any(actual_pitches.get(identity)!=pitch for identity,pitch in info['initial_register_pitches'].items()):
        raise ValueError('已选吉他旋律音区或演奏事件改变。')
    preservation=guitar.get('guitar_voice_preservation')
    if preservation:
        if preservation.get('version')!=1 or preservation.get('scope')!='vocal_patterns_only':
            raise ValueError('未知吉他器乐保留范围。')
        parent_path=Path(preservation['source_project']).resolve();identity=str(parent_path)
        if identity in _ancestors or len(_ancestors)>=64:raise ValueError('吉他器乐保留来源循环或过长。')
        if sha256(parent_path)!=preservation['source_sha256']:raise ValueError('吉他器乐保留来源变化。')
        parent=read_json(parent_path);base=parent['arrangements']['guitar']
        if (fingerprint(parent['shared_analysis'])!=fingerprint(shared) or
                fingerprint(parent['accepted_vocal_project'])!=fingerprint(vocal) or
                base.get('guitar_voice_plan')!=info or
                base.get('guitar_voice_entry_handover')!=guitar.get('guitar_voice_entry_handover')):
            raise ValueError('吉他器乐保留与当前来源或缩编计划不符。')
        require_voice_plan(shared,vocal,base,_ancestors+(identity,))
        from guitar_section_patterns import ordinary
        original={n['id']:n for n in base['notes'] if not ordinary(n)}
        actual={n['id']:n for n in guitar['notes'] if not ordinary(n)}
        if actual!=original:raise ValueError('演唱手型修改改变了受保护器乐音符。')
        return verify_realizations(guitar,info['articulation'],secondary_expression_verified=True,shared=shared,vocal=vocal)
    if guitar.get('instrumental_expression'):
        from guitar_instrumental_expression import validate_expression,expression_parent
        check=validate_expression(shared,vocal,guitar,replay=True)
        if not check['valid']:raise ValueError('吉他背景取舍不能由原声与上游计划重建：'+str(check['errors'][:6]))
        verify_realizations(expression_parent(guitar)['arrangements']['guitar'],info['articulation'],shared=shared,vocal=vocal)
        return verify_realizations(guitar,info['articulation'],secondary_expression_verified=True,shared=shared,vocal=vocal)
    return verify_realizations(guitar,info['articulation'],shared=shared,vocal=vocal)
