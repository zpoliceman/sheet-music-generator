"""Apply a reviewed change of grouping on an existing performance clock."""
from bisect import bisect_right
from copy import deepcopy


def regroup(rows, instruction):
    first=next(i for i,b in enumerate(rows) if abs(b['start_seconds']-instruction['old_time'])<.01)
    stop=next((i for i,b in enumerate(rows) if abs(b['start_seconds']-instruction['end_time'])<.01),len(rows))
    if first>=stop or abs(rows[stop-1]['end_seconds']-instruction['end_time'])>.02:
        raise ValueError('分组答复与录音边界不符。')
    source=rows[first:stop]
    operation=instruction['kind']
    if operation=='free_intro':
        if first or not source:
            raise ValueError('自由引子只能从录音开头开始。')
        if instruction.get('cue_only'):
            return rows[stop:]
        segment=[dict(source[0],end_tick=source[-1]['end_tick'],end_seconds=source[-1]['end_seconds'],
                      pickup=True,unmetered_intro=True,listening_expression='自由引子')]
    elif operation=='pair_bars':
        segment=[]
        for i in range(0,len(source),2):
            group=source[i:i+2]
            if any(b['meter']!=instruction['from_meter'] or b.get('pickup') for b in group):
                raise ValueError('待合并小节的原拍号不一致。')
            segment.append(dict(group[0],end_tick=group[-1]['end_tick'],end_seconds=group[-1]['end_seconds'],
                                meter=instruction['meter'],partial_group=len(group)<2))
    elif operation=='split_bars':
        segment=[]
        for b in source:
            if b['meter']!=instruction['from_meter']:
                raise ValueError('同一分组规则跨过了拍号转换。')
            middle=(b['start_tick']+b['end_tick'])//2
            segment.extend([dict(b,end_tick=middle,meter=instruction['meter']),
                            dict(b,start_tick=middle,meter=instruction['meter'])])
    else:
        raise ValueError('不支持的听审分组。')
    return rows[:first]+segment+rows[stop:]


def resize_clock(project, rows, regions, control=None, observations=None):
    """Change the notation unit while leaving each performed second and played pitch in place."""
    from listening_meter_projection import interpolate, PPQ
    vocal=project['accepted_vocal_project']
    timing=vocal['timing']
    knots=timing['knots']
    origin=timing.get('score_start_quarter',0)
    end=timing['measure_timeline'][-1]['end_tick']
    edges=sorted({0,end,*[edge for a,b,k in regions for edge in (a,b)]})
    mapped=[0]
    for a,b in zip(edges,edges[1:]):
        scales=[s for lo,hi,s in regions if lo<=a<b<=hi]
        if len(scales)>1:raise ValueError('记谱时值转换区间重叠。')
        mapped.append(mapped[-1]+(b-a)*(scales[0] if scales else 1))
    if control:
        edges,mapped=control
    def convert(t):
        if control and t<edges[0]:return mapped[0]+t-edges[0]
        if control and t>edges[-1]:return mapped[-1]+t-edges[-1]
        return interpolate(t,edges,mapped)
    def tick(t):return round(convert(t))
    def adapt(record):
        if isinstance(record,list):
            for item in record:adapt(item)
        if not isinstance(record,dict):return
        start=record.get('start_tick',record.get('tick'))
        if isinstance(start,(int,float)):
            for key in ('right_hand_duration_ticks','duration_ticks'):
                if isinstance(record.get(key),(int,float)):
                    record[key]=tick(start+record[key])-tick(start)
        for key,value in record.items():
            if key in ('start_tick','end_tick','tick','at_tick','begin_tick','entry_tick','chart_end_tick','playback_start_tick','playback_end_tick','actual_end_tick','notation_end_tick') and type(value) in (float,int):
                record[key]=tick(value)
            elif key not in ('timing','events','lyric_mapping','statistics','first_source_meter_correction'):
                adapt(value)
    adapt(vocal)
    adapt(project['arrangements']['guitar'])
    adapt(project['shared_analysis'])
    revised=[dict(k,quarter=origin+convert((k['quarter']-origin)*PPQ)/PPQ) for k in knots]
    if control:
        original_ticks=[(k['quarter']-origin)*PPQ for k in knots]
        original_secs=[k['seconds'] for k in knots]
        anchors=dict(observations or {})
        # Do not insert a second, nearly coincident clock point at an attack.
        points=sorted(set([*original_ticks,*edges,*anchors]))
        revised=[dict(quarter=origin+convert(t)/PPQ,
                      seconds=anchors.get(t,interpolate(t,original_ticks,original_secs))) for t in points]
        if any(y['seconds']<=x['seconds'] or y['quarter']<=x['quarter'] for x,y in zip(revised,revised[1:])):
            raise ValueError('新拍轴的相邻录音位置倒序。')
    from statistics import median
    tempo=median(60*(b['quarter']-a['quarter'])/(b['seconds']-a['seconds']) for a,b in zip(revised,revised[1:]))
    for t in (timing,project['shared_analysis']['timing']):
        t.update(steady_tempo_bpm=tempo,unrounded_tempo_bpm=tempo)
    revised_quarters=[k['quarter'] for k in revised]
    for event in vocal.get('tempo_events', []):
        # PDF preparation reads these event tempi as well as the displayed reference speed.
        q=origin+event['tick']/PPQ
        j=max(0,min(len(revised)-2,bisect_right(revised_quarters,q)-1))
        event['bpm']=60*(revised[j+1]['quarter']-revised[j]['quarter'])/(revised[j+1]['seconds']-revised[j]['seconds'])
    timing['knots']=revised
    project['shared_analysis']['timing']['knots']=deepcopy(revised)
    for b in rows:
        for field in ('start_tick','end_tick'):
            b[field]=tick(b[field])
    return rows


def regroup_score(project, rows, ops):
    from listening_meter_projection import interpolate, PPQ
    timing=project['accepted_vocal_project']['timing']
    seconds=[k['seconds'] for k in timing['knots']]
    ticks=[(k['quarter']-timing.get('score_start_quarter',0))*PPQ for k in timing['knots']]
    scale_regions=[]
    for op in ops:
        if 'notation_scale' in op:
            start=next(b['start_tick'] for b in rows if abs(b['start_seconds']-op['old_time'])<.01)
            end=next(b['end_tick'] for b in rows if abs(b['end_seconds']-op['end_time'])<.01)
            scale_regions.append((start,end,op['notation_scale']))
        if op.get('cue_only'):
            first=op['end_time']
            chars=project['accepted_vocal_project']['lyrics'].get('characters',[])
            if any(isinstance(c.get('start_seconds'),(int,float)) and c['start_seconds']<first for c in chars):
                raise ValueError('自由引子中有已定位的唱词，不能只标提示。')
            minute=int(first//60)
            timing['listening_intro_caption']=f'自由引子　{minute}:{first-60*minute:05.2f} 起进入第 1 小节'
            timing['initial_pickup_measure']=False
        rows=regroup(rows,op)
        if op['kind']=='split_bars':
            for b in rows:
                if op['old_time']<=b['start_seconds']<op['end_time']:
                    b['start_seconds']=round(interpolate(b['start_tick'],ticks,seconds),6)
                    b['end_seconds']=round(interpolate(b['end_tick'],ticks,seconds),6)
    # A last unmatched subgroup and pulses beyond the observed tail need no extra empty system.
    voice=project['accepted_vocal_project']
    last_tick=max((n['end_tick'] for n in [*voice['quantized_notes'],*project['arrangements']['guitar']['notes']]),default=0)
    tail=[r['start_seconds'] for r in timing.get('source_rhythm_review',{}).get('issues',[])
          if isinstance(r,dict) and r.get('kind')=='tail_not_observed' and 'start_seconds' in r]
    while len(rows)>1 and last_tick<=rows[-1]['start_tick'] and (rows[-1].get('partial_group') or any(s<=rows[-1]['start_seconds'] for s in tail)):
        rows.pop()
    if scale_regions:
        resize_clock(project,rows,scale_regions)
    for i,b in enumerate(rows,1):
        b.update(number=i,listening_rebarred=True)
    return rows


def rebuild_route(project, saved):
    """Move the existing repeat signs by performance interval and rebuild the unfolded route."""
    from guitar_variable_repeat import indexed_view,bar_signature,guitar_shared_view
    from guitar_repeat_readability import build_plan
    from guitar_repeat_plan import block_label,fingerprint
    shared,vocal,bars=indexed_view(project)
    guitar=guitar_shared_view(project)
    signatures=[bar_signature(project,b,guitar) for b in bars]
    prev=saved['actual_measure_timeline']
    new={(round(b['start_seconds'],4),round(b['end_seconds'],4)):b['number'] for b in bars}
    def remap(n):
        b=prev[n-1]
        try:return new[round(b['start_seconds'],4),round(b['end_seconds'],4)]
        except KeyError:raise ValueError('已确认反复内的小节被重新划分，需要核对回跳区间。')
    candidates=[]
    for g in saved.get('repeat_groups',[]):
        first,second,size=g['canonical_first'],g['second_first'],g['length_bars']
        for start in (first,second):
            if [remap(n) for n in range(start,start+size)]!=list(range(remap(start),remap(start)+size)):
                raise ValueError('反复入口和出口之间发生变化。')
        assessment=g.get('phrase_reuse_assessment',{})
        ending=g.get('second_ending')
        c=dict(first=remap(first),second=remap(second),last=remap(g['second_last']),length=size,method=g['method'],
               second_ending_last=remap(ending[-1]) if ending else None,reading_gain=assessment.get('reading_gain',1.),
               phrase_reuse_assessment=assessment)
        for key in ('variant_bars','melody_evidence'):
            if g.get(key):
                if remap(first)!=first or remap(second)!=second:
                    raise ValueError('反复变奏随新编号移动，需要核对。')
                c[key]=g[key]
        candidates.append(c)
    plan=build_plan(shared,vocal,project['arrangements']['guitar'],lambda s,v,g,n:signatures[n-1],
                    lambda *args:fingerprint(signatures),block_label,lambda *args:candidates,actual_timeline=bars)
    if len(plan['repeat_groups'])!=len(candidates):raise ValueError('原有反复路线未完整保留。')
    return {**saved,**plan,'actual_measure_timeline':bars,'actual_measure_signatures':signatures}


def compound_regions(bars, policy, confirmed_sections=()):
    # Consecutive subgroups can be paired independently on either side of a previously reviewed stretch.
    from itertools import groupby
    regions=[]
    for meter, group in groupby(bars,key=lambda b:b['meter']):
        rows=list(group)
        if meter!=policy['from_meter']:continue
        lo,hi=rows[0]['start_seconds'],rows[-1]['end_seconds']
        for reviewed in confirmed_sections:
            if min(hi,reviewed['end'])>max(lo,reviewed['start'])+.01:
                raise ValueError('原听审区内存在不同拍号，应先核对该段能否沿用。')
        regions.append(dict(kind='pair_bars',old_time=lo,end_time=hi,**policy))
    return regions
