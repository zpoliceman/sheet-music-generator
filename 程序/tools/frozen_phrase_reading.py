"""从冻结的吉他实弹中选纸面返回路线。每一遍人声独立排版。"""
from bisect import bisect_left,bisect_right
from collections import defaultdict
from math import ceil


def phrase_windows(voice):
    lines=defaultdict(list)
    for note in voice.get('quantized_notes',[]):
        if note.get('role')=='main' and note.get('line_index') is not None:
            lines[note['line_index']].append(note)
    return sorted((min(n['start_tick'] for n in ns),max(n['end_tick'] for n in ns),i)
                  for i,ns in lines.items())

def reading_gain(size,gap,lines,attacks,rowsize,rows_per_page=4,instrumental=False):
    """返回可节省的整行，扣除每次读标记、两条唱线和往返翻页的代价。"""
    if size<=3 or (lines<2 and not instrumental) or attacks==0:return 0.
    rows=size/max(1,rowsize); turn_pages=max(0,ceil((gap+size)/(max(1,rowsize)*rows_per_page))-1)
    return rows-.9-.25*rows-.55*turn_pages

def frozen_candidates(project,bars,signatures):
    voice=project['accepted_vocal_project'];lines=phrase_windows(voice)
    if not lines:return []
    arr=project['arrangements']['guitar'];onsets=sorted(n['start_tick'] for n in arr['notes'])
    count=len(bars); choices=[]; starts=[b['start_tick'] for b in bars]
    row_size=arr.get('configuration',{}).get('maximum_bars_per_reading_line',4)
    def first_lines(a,z):
        t,end=bars[a]['start_tick'],bars[z]['end_tick'];beat=1920//bars[a]['meter'][1]
        # 两遍允许在反复线前唱一个弱起；也允许段尾的另一种延长音进入房子。
        opening=[(abs(u-t),i) for u,v,i in lines if t-1.5*beat<=u<=t+beat and v>t]
        closing=[(abs(v-end),i) for u,v,i in lines if u<end and end-beat<=v<=end+beat]
        full=sum(t-1.5*beat<=u and v<=end+beat for u,v,i in lines)
        return opening,closing,full
    for a in range(count):
        for b in range(a+1,count):
            if signatures[a]!=signatures[b] or (a>0 and signatures[a-1]==signatures[b-1]):continue
            k=1
            while k<b-a and b+k<count and signatures[a+k]==signatures[b+k]:k+=1
            if k<=3:continue
            opts=[]
            for offset in range(k-3):
                for size in range(k-offset,3,-1):
                    i,j=a+offset,b+offset
                    left=first_lines(i,i+size-1);right=first_lines(j,j+size-1)
                    if not (left[0] and left[1] and right[0] and right[1]):continue
                    # 对齐两遍真正的乐句入口、收尾。跨度内仅三四个伴奏节型相同不创建返回。
                    span=bars[i+size-1]['end_seconds']-bars[i]['start_seconds']
                    gap=j-i-size; attacks=bisect_left(onsets,bars[i+size-1]['end_tick'])-bisect_left(onsets,bars[i]['start_tick'])
                    gain=reading_gain(size,gap,min(left[2],right[2]),attacks,row_size)
                    if gain<=0:continue
                    gap_seconds=bars[j]['start_seconds']-bars[i+size-1]['end_seconds']
                    method='repeat' if not gap else 'volta' if gap_seconds<=span and j+size<count else 'ds'
                    if method=='ds' and j+size==count:continue
                    stop=j+size
                    if method=='volta':
                        # 二房到下一句开始前结束，独立结尾至少完整写一小节。
                        loc=next((u for u,_,_ in lines if u>=bars[stop]['end_tick']),None)
                        if loc is not None:stop=max(stop,min(count-1,bisect_right(starts,loc)-2))
                    assessment=dict(continuous_return_seconds=bars[j+size-1]['end_seconds']-bars[j]['start_seconds'],
                        valid=True,version=2,variant_regions=0,reading_gain=gain,shared_note_duration_ratio=1.,
                        phrase_evidence=[dict(opening=min(v[0])[1],closing=min(v[1])[1],whole_lines=v[2]) for v in (left,right)])
                    opts.append(dict(first=i+1,second=j+1,length=size,last=j+size,second_ending_last=stop+1 if method=='volta' else None,
                        method=method,reading_gain=gain,phrase_reuse_assessment=assessment))
            if opts:choices.append(max(opts,key=lambda v:(v['reading_gain'],v['length'])))
    return choices

def instrumental_candidates(project,bars,signatures):
    """把原工程标出的完整器乐段相互比较，保留引子、尾奏的独立位置。"""
    from itertools import combinations
    sections=project.get('shared_analysis',{}).get('sections',[])
    voice=phrase_windows(project['accepted_vocal_project'])
    starts=[b['start_tick'] for b in bars]
    notes=project['arrangements']['guitar']['notes']
    segments=[]
    for section in sections:
        if section.get('kind') not in ('interlude','instrumental'):continue
        first=bisect_left(starts,section['start_tick'])
        last=bisect_left(starts,section['end_tick'])
        if not 0<=first<last<=len(bars):continue
        t,z=bars[first]['start_tick'],bars[last-1]['end_tick']
        if max(abs(t-section['start_tick']),abs(z-section['end_tick']))>240:continue
        if any(begin<z and end>t for begin,end,_ in voice):continue
        if len(set(signatures[first:last]))<2:continue
        segments.append((first,last,sum(t<=n['start_tick']<z for n in notes)))
    out=[]
    for (i,end,attacks),(j,stop,_) in combinations(segments,2):
        size=end-i
        if not (i<end<=j<stop<=len(bars)) or size!=stop-j or signatures[i:end]!=signatures[j:stop]:continue
        gain=reading_gain(size,j-end,0,attacks,4,instrumental=True)
        if gain<=0:continue
        seconds=bars[stop-1]['end_seconds']-bars[j]['start_seconds']
        method='repeat' if end==j else 'volta' if j-end<=size and stop<len(bars) else 'ds'
        if method=='ds' and stop==len(bars):continue
        out.append(dict(first=i+1,second=j+1,length=size,last=stop,method=method,
            second_ending_last=stop+1 if method=='volta' else None,reading_gain=gain,
            phrase_reuse_assessment=dict(continuous_return_seconds=seconds,valid=True,version=2,
            variant_regions=0,reading_gain=gain,shared_note_duration_ratio=1.,phrase_evidence='two_complete_instrumental_sections')))
    return out

def written_out_plan(project, saved):
    """Expand the approved print order, retaining each occurrence from the original performance."""
    from guitar_variable_repeat import indexed_view
    from guitar_repeat_readability import build_plan
    from guitar_repeat_plan import block_label

    shared, vocal, bars = indexed_view(project)
    signatures = saved['actual_measure_signatures']
    linear = build_plan(shared, vocal, project['arrangements']['guitar'],
                        lambda s, v, g, n: signatures[n - 1], lambda *args: saved['source_music_sha256'],
                        block_label, lambda *_: [], actual_timeline=bars)
    return {**saved, **linear, 'variant_printed_bars': 0, 'shared_span_bars': 0,
            'actual_measure_timeline': bars, 'no_fold_reason': '已确认的顺写版式'}


def frozen_plan(project,old,excluded=()):
    if not old.get('blocks'):return old
    from guitar_variable_repeat import indexed_view,bar_signature,guitar_shared_view
    from guitar_repeat_readability import build_plan
    from guitar_repeat_plan import block_label,fingerprint
    shared,vocal,bars=indexed_view(project);guitar=guitar_shared_view(project)
    signatures=[bar_signature(project,b,guitar) for b in bars]

    from similar_accompaniment import similar_candidates
    from guitar_repeat_readability import select_candidates
    # Keep the reading route already accepted in earlier editions. New returns
    # cannot cross an existing sign or consume an existing ending.
    saved_groups=old.get('repeat_groups') or []
    if saved_groups:
        existing=[]
        for group in saved_groups:
            assessment=group.get('phrase_reuse_assessment')
            if not assessment or not assessment.get('valid'):
                continue
            ending=group.get('second_ending')
            existing.append(dict(first=group['canonical_first'],second=group['second_first'],
                last=group['second_last'],length=group['length_bars'],method=group['method'],
                second_ending_last=ending[-1] if ending else None,reading_gain=assessment.get('reading_gain',1.),
                phrase_reuse_assessment=assessment,**{k:group[k] for k in ('variant_bars','melody_evidence') if k in group},excerpt_only=group.get('refrain_reprise',False)))
    else:
        choices=frozen_candidates(project,bars,signatures)+instrumental_candidates(project,bars,signatures)
        existing=select_candidates(choices,len(bars))
    from sung_phrase_returns import whole_phrase_candidates
    whole = whole_phrase_candidates(project, bars)
    choices = existing + whole + similar_candidates(project, bars, signatures)
    choices=[c for c in choices if (c["first"],c["second"],c["length"]) not in excluded]
    if saved_groups and select_candidates(choices,len(bars)) == existing:
        return old
    if not choices:return old
    plan=build_plan(shared,vocal,project['arrangements']['guitar'],lambda s,v,g,n:signatures[n-1],
                    lambda value:old.get('source_music_sha256') or fingerprint(signatures),block_label,
                    lambda *_:choices,actual_timeline=bars)
    if not plan['repeat_groups']:return old
    result={**old,**plan,'actual_measure_timeline':bars,'actual_measure_signatures':signatures,'variant_printed_bars':0,
            'shared_span_bars':plan['saved_bars'],'no_fold_reason':None,'frozen_reading_revision':1}
    from similar_accompaniment import first_guitar_sources
    shared_pairs=first_guitar_sources(plan)
    result['first_performance_guitar'] = {str(k):v for k,v in shared_pairs.items()}
    from guitar_repeat_variants import variant_pairs
    variants={pair for g in plan['repeat_groups'] for pair in variant_pairs(g)}
    result['variant_printed_bars']=len(variants)
    result['shared_span_bars']=sum(g['length_bars'] for g in plan['repeat_groups'])
    for block in result['blocks']:
        for other in block['occurrences'][1:]:
            a=block['canonical_first']-1;b=other['first']-1;k=block['length_bars']
            for offset in range(k):
                if (a+offset+1,b+offset+1) in variants:continue
                if signatures[a+offset]!=signatures[b+offset] and shared_pairs.get(b+offset+1)!=a+offset+1:
                    raise ValueError('共用小节缺少第一遍伴奏来源')
    from guitar_repeat_readability import expand_printed_bars,expand_route
    if expand_printed_bars(result)!=list(range(1,len(bars)+1)) or expand_route(result)!=[o['id'] for o in result['route']]:
        raise ValueError('反复和分房标记未能完整走回原曲，停止出谱。')
    return result
