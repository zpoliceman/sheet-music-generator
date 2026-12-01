"""完整指型、实际性质音与持续按弦共同选路径，原来源音符保持。"""
from copy import deepcopy
from accompaniment_arrange import TUNING,grip_info
from accompaniment_analysis import SongClock
from guitar_capo import capo_at,fret_at
from guitar_grip_policy import effective_frets,grip_position_path
from guitar_full_grips import candidates, fixed_grip_mode
from guitar_complete_grip_motion import base_frets,derive as motion_plan,locked_note_ids


def solve(guitar,vocal,harmony,target_bass):
    charts=guitar['fingering_diagrams'];notes=guitar['notes'];clock=SongClock(vocal)
    choices={};local={};last={};protected={};chords={c['id']:c for c in harmony};quality_costs={};locked=locked_note_ids(guitar)
    for index,chart in enumerate(charts):
        if not chart.get('stable_vocal_shape_key'):continue
        ns=[n for n in notes if chart['start_tick']<=n['start_tick']<chart['end_tick']]
        if not ns:continue
        if any(not n.get('stable_vocal_pattern_id') or n['end_tick']>chart['end_tick'] for n in ns):return None,{'valid':False,'reason':'prototype_scope_not_fully_generated'}
        protected[index]=any(n['id'] in locked or n.get('_locked') or n.get('locked') or n.get('lock_fingering') or n.get('source_melody_id') or n.get('source_voice_id') or n.get('voice_realization_group') or n.get('voice_source_claim_ids') or n.get('source_request_id') or n.get('source_request_ids') for n in ns)
        if protected[index]:continue
        local[index]={n['id']:n for n in ns};last[index]=max(n['start_tick'] for n in ns)
        rows=candidates(chords[chart['chord_id']],chart['capo'],target_bass,tuple(chart['full_grip_upper_strings']),
                        allow_omitted_plucked_tones=chart.get('allow_omitted_plucked_tones',False),
                        fixed_grip=fixed_grip_mode(guitar['configuration']))
        if not rows:return None,{'valid':False,'reason':'prototype_no_complete_shapes','chart':chart['id']}
        choices[index]=rows
        quality=[]
        for _,shape,bass in rows:
            missing=0
            for identity in {n['chord_id'] for n in ns}:
                chord=chords[identity];required=(set(chord['pitch_classes'])-{(chord['root_pc']+7)%12})|{chord['bass_pc']}
                selected=[n for n in ns if n['chord_id']==identity]
                played={(TUNING[bass if n['right_hand_token']=='B' else int(n['right_hand_token'])]+shape['capo']+shape['frets'][str(bass if n['right_hand_token']=='B' else int(n['right_hand_token']))])%12 for n in selected}
                fixed=[n for n in notes if not n.get('stable_vocal_pattern_id') and min(chord['end_tick'],n['end_tick'])-max(chord['start_tick'],n['start_tick'])>=120]
                played|={n['pitch_midi']%12 for n in fixed};missing+=len(required-played)
            quality.append(missing)
        quality_costs[index]=quality
    ticks=sorted({t for n in notes for t in (n['start_tick'],n['end_tick'])}|{t for d in charts for t in (d['start_tick'],d['end_tick'])})
    active_by_tick={t:[n for n in notes if n['start_tick']<=t<n['end_tick']] for t in ticks}
    costs={};previous_allowed={};traces=[];prev_tick=None;prev_chart=None;states_seen=0
    for tick in ticks:
        ci=next((i for i,d in enumerate(charts) if d['start_tick']<=tick<d['end_tick']),None)
        chart=charts[ci] if ci is not None else None;active=active_by_tick[tick]
        rows=choices.get(ci,[((),chart,None)])
        changed=ci!=prev_chart;capo=capo_at(guitar,tick)
        delta=0 if prev_tick is None else capo-capo_at(guitar,prev_tick)
        seconds=.001 if prev_tick is None else max(.001,clock.seconds(tick)-clock.seconds(prev_tick))
        transition={}
        if changed and prev_tick is not None:
            for position in range(1,21):
                offered=[(cost+.1*abs(position+delta-key[1]),key) for key,cost in costs.items()
                         if position+delta in previous_allowed[key] and abs(position+delta-key[1])/seconds<=24+1e-8]
                if offered:transition[position]=min(offered)
        current={};allowed_for_state={};trace={}
        for candidate_index,(rank,shape,bass) in enumerate(rows):
            base={int(s):f for s,f in shape['frets'].items()} if shape and active else {}
            held_base=base_frets(chart,notes,active,tick,guitar['configuration'],locked)
            if not held_base:base={}
            realized=[]
            for n in active:
                if ci in choices and n['id'] in local[ci]:
                    string=bass if n.get('right_hand_token')=='B' else int(n['right_hand_token'])
                    realized.append({**n,'string':string,'fret':shape['frets'][str(string)]})
                else:realized.append({**n,'fret':fret_at(n,guitar,tick)})
            per_string={}
            for n in realized:per_string.setdefault(n['string'],set()).add(n['fret'])
            if any(len(fs)>1 for fs in per_string.values()):continue
            effective=effective_frets(base,realized)
            if grip_info(effective) is None:continue
            positives=[f for f in effective.values() if f>0]
            allowed=range(max(1,max(positives,default=1)-5),min(positives,default=20)+1)
            price=0.
            if ci in choices and (changed or prev_tick is None):
                canonical_exists=any(r[0][0]==-1 for r in rows)
                price=10000*quality_costs[ci][candidate_index]+(1000 if canonical_exists and rank[0]!=-1 else 0)+.02*candidate_index+2*sum(f>4 for f in shape['frets'].values())+.05*sum(max(0,f-4) for f in shape['frets'].values())
                if shape['frets']!=chart['frets']:price+=.5
            for position in allowed:
                key=(candidate_index,position)
                if prev_tick is None:cost=.01*abs(position-1);before=None
                elif changed:
                    if position not in transition:continue
                    cost,before=transition[position]
                else:
                    offered=[(cost+.1*abs(position+delta-old[1]),old) for old,cost in costs.items() if old[0]==candidate_index
                             and position+delta in previous_allowed[old] and abs(position+delta-old[1])/seconds<=24+1e-8]
                    if not offered:continue
                    cost,before=min(offered)
                current[key]=cost+price;trace[key]=before;allowed_for_state[key]=allowed
        if not current:return None,{'valid':False,'reason':'joint_full_grip_no_path','tick':tick,'chart':chart['id'] if chart else None}
        states_seen+=len(current);traces.append((tick,ci,trace));costs=current;previous_allowed=allowed_for_state;prev_tick=tick;prev_chart=ci
    winner=min(costs,key=costs.get);selected={};positions=[]
    for tick,ci,trace in reversed(traces):
        if ci in choices:
            if ci in selected and selected[ci]!=winner[0]:raise ValueError('Within-chart shape changed without a new plan boundary')
            selected[ci]=winner[0]
        positions.append({'tick':tick,'position':winner[1]});winner=trace[winner]
    positions.reverse();result=deepcopy(guitar);edits=[];new_notes={n['id']:n for n in result['notes']}
    for ci,selected_index in selected.items():
        _,shape,bass=choices[ci][selected_index];chart=result['fingering_diagrams'][ci];before=deepcopy(chart['frets'])
        for field in ('common_grip_id','common_grip_fallback','full_grip_template_id','full_grip_template_transpose','full_grip_bass_adaptation'):chart.pop(field,None)
        chart.update(deepcopy(shape))
        for identity,old in local[ci].items():
            n=new_notes[identity];string=bass if n.get('right_hand_token')=='B' else int(n['right_hand_token']);fret=shape['frets'][str(string)]
            n.update(string=string,fret=fret,pitch_midi=TUNING[string]+shape['capo']+fret,
                finger=shape['fingers'].get(string,shape['fingers'].get(str(string),0)),hand_position=shape['position'])
        if before!=shape['frets']:edits.append({'chart':chart['id'],'start_tick':chart['start_tick'],'end_tick':chart['end_tick'],'before_frets':before,'after_frets':shape['frets']})
    check=grip_position_path(result,vocal)
    if not check['valid']:return None,{'valid':False,'reason':'independent_geometry_recheck_failed','check':check}
    result['hand_positions']=check['positions'];result['grip_hand_positions']=deepcopy(check['positions'])
    result['complete_grip_motion']=motion_plan(result)
    return result,{'valid':True,'path':check,'audit':{'method':'joint_complete_grip_path_v1','states_seen':states_seen,'local_voicing_edits':edits,
        'right_hand_pattern_and_times_unchanged':True,'source_notes_not_edited':True}}
