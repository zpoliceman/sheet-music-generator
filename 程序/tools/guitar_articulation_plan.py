"""Pure, versioned guitar unison sharing and evidence-backed rearticulation.
Raw claims remain immutable; only the new guitar realization is projected.
"""
from copy import deepcopy
import hashlib,json

POLICY={'version':1,'minimum_attack_ticks':120,'minimum_onset_activation':.48,
        'minimum_spectral_rise':1.18,'same_peak_frame_tolerance':1.01,
        'source_claims_retained':True,'manual_locks_retained':True}

# 新生成使用第二版；旧计划继续使用第一版的完整原规则。
POLICY_V2={**POLICY,'version':2,'actual_instrumental_scope':True,
           'release_automatic_tail_at_next_selected_attack':True}


def articulation_policy(version):
    if type(version) is not int or version not in (1,2):
        raise ValueError('未知吉他持续／重拨策略版本。')
    return POLICY if version==1 else POLICY_V2


def instrumental_scopes(shared):
    return [{key:deepcopy(section[key]) for key in ('kind','start_tick','end_tick')}
            for section in shared.get('sections',[]) if section['kind'] in ('intro','interlude','outro')]


def fingerprint(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,ensure_ascii=False,separators=(',',':')).encode('utf-8')).hexdigest()

def derive(notes, core_ids, locked_ids, attacks, policy=None, scopes=None):
    policy=policy or POLICY
    if policy not in (POLICY,POLICY_V2):raise ValueError('未知吉他持续／重拨策略。')
    current=policy==POLICY_V2
    if current:
        if not isinstance(scopes,list) or any(set(s)!= {'kind','start_tick','end_tick'} or
                s['kind'] not in ('intro','interlude','outro') or
                type(s['start_tick']) is not int or type(s['end_tick']) is not int or
                not 0<=s['start_tick']<s['end_tick'] for s in scopes):
            raise ValueError('新版吉他缩编需要实际器乐段的半开拍位范围。')
    def same_scope(a,b):
        if not current:return a['section']==b['section']
        return any(s['start_tick']<=a['start_tick']<s['end_tick'] and
                   s['start_tick']<=b['start_tick']<s['end_tick'] for s in scopes)
    original={n['id']:deepcopy(n) for n in notes}
    if len(original)!=len(notes):raise ValueError('吉他原始请求编号重复。')
    cores=[n for n in notes if n['id'] in core_ids]
    parent={n['id']:n['id'] for n in notes};paired=set();decisions=[]
    def find(x):
        while parent[x]!=x:parent[x]=parent[parent[x]];x=parent[x]
        return x
    def join(a,b):parent[find(a)]=find(b)
    for n in notes:
        if n['id'] in core_ids or n['id'] in locked_ids or n.get('role') not in ('bass','harmony'):continue
        matching=[c for c in cores if c['id'] not in locked_ids and c['pitch_midi']==n['pitch_midi']
                  and same_scope(c,n) and c['start_tick']<n['end_tick'] and n['start_tick']<c['end_tick']]
        if not matching:continue
        # Only the currently selected single source line shares an optional prototype.
        if len({c.get('source_backbone_section_id') for c in matching})>1:continue
        if len({c.get('source_voice_id') for c in matching+[n] if c.get('source_voice_id') is not None})>1:continue
        for c in matching:join(n['id'],c['id']);paired.update((n['id'],c['id']))
    groups={}
    for identity in sorted(paired):groups.setdefault(find(identity),[]).append(original[identity])
    result=[deepcopy(n) for n in notes if n['id'] not in paired];realizations=[];claims=[];boundary_releases=[]
    for group in sorted(groups.values(),key=lambda g:min(n['start_tick'] for n in g)):
        primary=sorted((n for n in group if n['id'] in core_ids),key=lambda n:(n['start_tick'],n['id']))
        secondary=sorted((n for n in group if n['id'] not in core_ids),key=lambda n:(n['start_tick'],n['id']))
        group_id='voice_'+fingerprint(sorted(n['id'] for n in group))[:16]
        begins={n['start_tick'] for n in primary};start=min(n['start_tick'] for n in group)
        end=max(max(n['end_tick'] for n in primary),max((n['end_tick']//120*120 for n in secondary),default=0))
        begins.add(start)
        for n in secondary:
            info=attacks.get(n['id'],{'supported':False,'status':'no_pitch_specific_evidence'})
            same=any(n['start_tick']==c['start_tick'] or (
                info.get('peak_seconds') is not None and c.get('source_attack_seconds') is not None
                and abs(info['peak_seconds']-c['source_attack_seconds'])<=info.get('frame_seconds',0)*policy['same_peak_frame_tolerance']) for c in primary)
            independent=bool(info.get('supported')) and not same
            if independent:begins.add(n['start_tick'])
            action='shared_source_attack' if same else 'preserve_verified_same_pitch_repluck' if independent else 'share_existing_pitch_without_unverified_extra_attack'
            decisions.append({'prototype_id':n['id'],'group':group_id,'action':action,
                'roles':[n['role'],'instrumental_melody'],'source_claim_ids':[c['id'] for c in primary],
                'original_interval':[n['start_tick'],n['end_tick']],'pitch_midi':n['pitch_midi'],
                'attack_evidence':deepcopy(info),'role_selection_requires_review':not same and not independent})
        if current:
            # 只释放超出全部源主线释放点的自动伴随尾音；原始源音符和已核验的新攻击不删除。
            source_finish=max(n['end_tick'] for n in primary)
            primary_ids={n['id'] for n in primary}
            voices={n.get('source_voice_id') for n in primary}
            following=[n for n in cores if n['id'] not in primary_ids and
                       n['pitch_midi']!=primary[0]['pitch_midi'] and n['start_tick']>=source_finish and
                       same_scope(primary[-1],n) and len(voices)==1 and n.get('source_voice_id') in voices]
            if following:
                next_source=min(following,key=lambda n:(n['start_tick'],n['id']))
                release=min(end,next_source['start_tick'])
                # 已核验重拨若离新入口不足十六分，不裁短或删除它，继续交给完整配弦检查。
                if release<end and release-max(begins)>=policy['minimum_attack_ticks']:
                    boundary_releases.append({'group':group_id,'old_end_tick':end,'new_end_tick':release,
                        'source_finish_tick':source_finish,'next_source_note_id':next_source['id'],
                        'reason':'automatic_companion_tail_released_at_next_selected_attack'})
                    end=release
        ticks=sorted(t for t in begins if start<=t<end)
        for i,tick in enumerate(ticks):
            finish=ticks[i+1] if i+1<len(ticks) else end
            if finish-tick<policy['minimum_attack_ticks']:raise ValueError('同音投影产生短于十六分的拨弦。')
            owner=next((c for c in primary if c['start_tick']==tick),None)
            if owner is None:owner=next((c for c in primary if c['start_tick']<=tick<c['end_tick']),primary[0])
            note=deepcopy(owner)
            identity=owner['id'] if owner['start_tick']==tick else 'guitar_voice_'+fingerprint([group_id,tick])[:20]
            note.update(id=identity,start_tick=tick,end_tick=finish,voice_realization_group=group_id,
                voice_source_claim_ids=[c['id'] for c in primary],voice_reduction_version=policy['version'],
                voice_base_pitch_midi=owner['pitch_midi'],voice_roles=sorted({n['role'] for n in group}),
                source_request_pitch_midi=owner['source_request_pitch_midi'])
            if owner['start_tick']!=tick:
                same_time=[n for n in secondary if n['start_tick']==tick]
                note['source_attack_seconds']=(same_time[0].get('source_attack_seconds') if same_time else None)
                note['voice_articulation']='verified_repluck' if any(attacks.get(n['id'],{}).get('supported') for n in same_time) else 'arranged_companion_start'
            else:note['voice_articulation']='selected_source_attack'
            result.append(note);realizations.append(deepcopy(note))
        for c in primary:
            claims.append({'source_request':deepcopy(c),'group':group_id,
                'realization_ids':[n['id'] for n in realizations if n['voice_realization_group']==group_id
                                   and n['start_tick']<c['end_tick'] and c['start_tick']<n['end_tick']]})
    result.sort(key=lambda n:(n['start_tick'],n['id']))
    if len({n['id'] for n in result})!=len(result):raise ValueError('吉他共同发声编号冲突。')
    plan={'version':policy['version'],'policy':deepcopy(policy),'input_notes':deepcopy(notes),'core_ids':sorted(core_ids),
          'locked_ids':sorted(locked_ids),'attack_checks':deepcopy(attacks),'decisions':decisions,
          'claims':claims,'realizations':realizations,'output_notes_sha256':fingerprint(result),
          'whole_song_music_verified':False,'normal_publication_allowed':False}
    if current:
        plan['instrumental_scopes']=deepcopy(scopes)
        plan['boundary_releases']=boundary_releases
    return result,plan

def boundary_companion_projection(note,arrangement,shared,vocal):
    """Replay the existing generated-tail handover; selected lead notes never enter here."""
    if shared is None or vocal is None or not arrangement.get('continuous_boundary_releases'):
        return note
    if (arrangement.get('configuration', {}).get('vocal_entry_handover_version', 0)
            and note['id'] not in {row['note_id'] for row in arrangement['continuous_boundary_releases']}):
        return note
    from continuous_accompaniment_seed import release_ordinary_boundary_tails
    stage={'guitar':{'notes':[deepcopy(note)]}}
    if arrangement.get('configuration', {}).get('vocal_entry_handover_version', 0):
        stage['guitar'].update(configuration=deepcopy(arrangement['configuration']),
            guitar_voice_plan=deepcopy(arrangement.get('guitar_voice_plan', {})),
            vocal_entry_prototype_source=deepcopy(arrangement.get('vocal_entry_prototype_source', {})),
            initial_companion_register_protection=deepcopy(arrangement.get('initial_companion_register_protection', {})),
            manual_locked_note_ids=deepcopy(arrangement.get('manual_locked_note_ids', [])))
    release_ordinary_boundary_tails(shared,stage,first_source=bool(vocal.get('first_source_meter_correction')))
    expected=stage['guitar'].get('continuous_boundary_releases',[])
    if expected and any(row not in arrangement['continuous_boundary_releases'] for row in expected):
        raise ValueError('自动伴随音的边界释放不能由乐句入口重建：'+note['id'])
    return stage['guitar']['notes'][0]


def verify_realizations(arrangement,plan,secondary_expression_verified=False,shared=None,vocal=None):
    if shared is not None and vocal is not None:
        from continuous_accompaniment_seed import validate_vocal_entry_handover
        validate_vocal_entry_handover(shared, vocal, arrangement)
    if plan.get('version')!=plan['policy'].get('version'):
        raise ValueError('吉他持续／重拨计划与策略版本不一致。')
    scopes=plan.get('instrumental_scopes')
    if plan['policy']==POLICY_V2 and shared is not None and scopes!=instrumental_scopes(shared):
        raise ValueError('吉他缩编的实际器乐段范围改变。')
    expected,replayed=derive(plan['input_notes'],set(plan['core_ids']),set(plan['locked_ids']),
                             plan['attack_checks'],plan['policy'],scopes)
    if plan['policy']==POLICY_V2 and replayed['boundary_releases']!=plan.get('boundary_releases'):
        raise ValueError('自动伴随尾音释放不能由源主线重建。')
    if fingerprint(expected)!=plan['output_notes_sha256']:raise ValueError('吉他持续／重拨计划不能重建。')
    actual={n['id']:n for n in arrangement['notes']};original={n['id']:n for n in plan['input_notes']}
    if len(actual)!=len(arrangement['notes']):raise ValueError('吉他演奏事件编号重复。')
    # Only instrumental notes belong to this layer. New vocal patterns and fills are checked by their own layers.
    if arrangement.get('guitar_voice_entry_handover'):
        from guitar_entry_handover import entry_records
        entry_records(arrangement)
    groups={}
    for n in expected:
        n=deepcopy(n)
        if n['id'] not in plan['core_ids'] and not n.get('voice_realization_group'):
            if secondary_expression_verified and n['id'] not in plan['locked_ids']:
                continue
            if n['id'] not in plan['locked_ids']:
                n=boundary_companion_projection(n,arrangement,shared,vocal)
                from guitar_entry_handover import project_generated_entry
                n=project_generated_entry(n,arrangement,shared)
            # Independently validated later layers may rearticulate a generated companion.
            # Source lead claims and shared realizations never use this exception.
            from guitar_instrumental_register import projected_source_note
            n=projected_source_note(n,arrangement)
        if n['id'] not in actual:raise ValueError('吉他缩编丢失选定演奏事件：'+n['id'])
        a=actual[n['id']]
        if n.get('source_request_pitch_midi') is not None and (a['pitch_midi']-n['source_request_pitch_midi'])%12:
            raise ValueError('吉他旋律骨干的实际音高改变。')
        if any(a.get(k)!=n.get(k) for k in ('start_tick','end_tick','source_request_pitch_midi','voice_realization_group','voice_source_claim_ids','voice_base_pitch_midi','voice_articulation')):
            differences={k:{'expected':n.get(k),'actual':a.get(k)} for k in ('start_tick','end_tick','source_request_pitch_midi','voice_realization_group','voice_source_claim_ids','voice_base_pitch_midi','voice_articulation') if a.get(k)!=n.get(k)}
            raise ValueError('吉他缩编的攻击、释放或来源关系改变：'+n['id']+' '+str(differences))
        if n.get('voice_realization_group'):groups.setdefault(n['voice_realization_group'],set()).add(a['pitch_midi']-n['pitch_midi'])
        if n['id'] in plan['locked_ids'] and any(a.get(k)!=n.get(k) for k in ('pitch_midi','string','fret')):raise ValueError('吉他缩编改变人工保护音。')
    if any(len(v)!=1 for v in groups.values()):raise ValueError('同一持续／重拨声部发生不一致的八度移动。')
    for claim in plan['claims']:
        c=claim['source_request'];parts=sorted((actual[i] for i in claim['realization_ids']),key=lambda n:n['start_tick'])
        cursor=c['start_tick']
        for n in parts:
            if n['start_tick']>cursor:raise ValueError('旋律骨干的完整持续区间缺失。')
            cursor=max(cursor,min(c['end_tick'],n['end_tick']))
        if cursor!=c['end_tick'] or not any(n['start_tick']==c['start_tick'] for n in parts):raise ValueError('旋律骨干的攻击或完整持续未实现。')
    return {'valid':True,'source_claims':len(plan['core_ids']),'shared_groups':len(groups),
            'verified_replucks':sum(d['action']=='preserve_verified_same_pitch_repluck' for d in plan['decisions']),
            'musical_accuracy_verified':False}
