"""Rebar an approved performance by recording time; rebuild notation without re-arranging it."""
from bisect import bisect_right, bisect_left
from copy import deepcopy

from listening_meter_projection import grid_id, interpolate, PPQ


def notation_map(source_edges, destination_edges, note_ticks):
    """Bound rounding by the printer's shortest duration and preserve event order."""
    xs, ys = [source_edges[0]], [destination_edges[0]]
    owned = sorted(set(note_ticks))
    for a,b,left,right in zip(source_edges,source_edges[1:],destination_edges,destination_edges[1:]):
        points = owned[bisect_right(owned,a):bisect_left(owned,b)]
        if b-a != right-left:
            grid = next((k for k in (60,30,15) if (right-left)%k==0 and
                         (len(points)+1)*k<=right-left and all(t%k==0 for t in [a,b,*points])),15)
            if (len(points)+1)*grid>right-left:
                raise ValueError('原有拨音和唱音无法排进已确认的记谱时值。')
            for i,t in enumerate(points):
                raw = left+(t-a)*(right-left)/(b-a)
                y = max(ys[-1]+grid,min(right-(len(points)-i)*grid,left+round((raw-left)/grid)*grid))
                xs.append(t);ys.append(y)
        xs.append(b);ys.append(right)
    return xs,ys


def project_reviewed_bars(project, baseline, policy, use_edition=False):
    """All bar numbers refer to the received PDF, before any reviewed deletion."""
    if grid_id(baseline)!=policy['basis']:
        raise ValueError('本次听审的谱面已经改变。')
    v=project['accepted_vocal_project'];g=project['arrangements']['guitar'];timing=v['timing']
    from accompaniment_analysis import SongClock
    from beat_phase_alignment import display_measure
    clock=SongClock(v)
    rows=deepcopy(baseline)
    indexes={int(s):i for i,b in enumerate(rows) if (s:=display_measure(v,b['number'])).isdigit()}
    nodes=[b['start_tick'] for b in rows]+[rows[-1]['end_tick']]
    changed=set();seconds={};moved={}
    for h in policy.get('heads',[]):
        i=indexes[h['bar']];at=h['at']
        if 'word' in h:
            ci=h['word']
            if v['lyrics']['characters'][ci]['text']!=h['text']:
                raise ValueError('原词与听审标记不匹配。')
            notes=[n for n in v['quantized_notes'] if n.get('lyric_index')==ci and not n.get('grace')]
            if h.get('main'):notes=[n for n in notes if n['role']=='main']
            chosen=min(notes,key=lambda n:abs(clock.seconds(n['start_tick'])-at))
            if abs(clock.seconds(chosen['start_tick'])-at)>.15:raise ValueError('首拍对应的唱音不符。')
            tick=chosen['start_tick']
            if h.get('main'):moved[ci]=chosen['id']
        else:
            if 'pulse_divisor' in h:
                step=PPQ//h['pulse_divisor'];tick=round(clock.tick(at)/step)*step
            else:
                notes=[n for n in g['notes'] if isinstance(n.get('source_attack_seconds'),(int,float))]
                chosen=min(notes,key=lambda n:abs(n['source_attack_seconds']-at))
                if abs(chosen['source_attack_seconds']-at)>.15:raise ValueError('附近没有确认的乐器起音。')
                tick=chosen['start_tick']
        nodes[i]=tick;seconds[tick]=at;changed.add(i)
    if 'carry_from' in policy:
        i=indexes[policy['carry_from']]
        delta=nodes[i]-baseline[i]['start_tick']
        for j in range(i+1,len(rows)):
            nodes[j]+=delta;changed.add(j)
        # Audio duration and its last played note limit the final, possibly partial, measure.
        if nodes[-2]>=nodes[-1]:raise ValueError('顺延超过录音结束。')
    for left,right in policy.get('bridges',[]):
        lo,hi=indexes[left],indexes[right]
        # Allow time for the explicitly sustained bar at the far end; the other bars share the remaining pulses.
        weights=[(baseline[j]['end_tick']-baseline[j]['start_tick'])*(1.25 if str(int(display_measure(v,baseline[j]['number']))) in policy.get('expression',{}) else 1) for j in range(lo,hi)]
        start=seconds.get(nodes[lo],clock.seconds(nodes[lo]))
        end=seconds.get(nodes[hi],clock.seconds(nodes[hi]))
        attacks=[a for measure in g.get('source_rhythm_evidence',{}).get('measures',[])
                 for a in measure.get('attacks',[]) if a.get('strength',0)>0 and 'seconds' in a]
        advance=0
        for j,w in enumerate(weights[:-1],lo+1):
            advance+=w
            target=start+(end-start)*advance/sum(weights)
            nearby=[a for a in attacks if abs(a['seconds']-target)<=.28]
            if nearby:
                # Reward an existing instrument attack close to the expected beat.
                # Duplicate detections from related stems count as a single candidate.
                from math import log1p
                hit=max(nearby,key=lambda a:log1p(a['strength'])-.9*abs(a['seconds']-target))
                target=hit['seconds']
            performed=[n for n in g['notes'] if isinstance(n.get('source_attack_seconds'),(int,float))
                       and abs(n['source_attack_seconds']-target)<.085 and abs(clock.seconds(n['start_tick'])-target)<.13]
            nodes[j]=(min(performed,key=lambda n:abs(n['source_attack_seconds']-target))['start_tick']
                      if performed else round(clock.tick(target)/60)*60)
            seconds[nodes[j]]=target
            changed.add(j)
    for k,meter in policy.get('meters',{}).items():rows[indexes[int(k)]]['meter']=meter
    for k,caption in policy.get('expression',{}).items():rows[indexes[int(k)]]['listening_expression']=caption
    removed={indexes[j] for j in policy.get('omit',[])}
    last=indexes[policy['last']] if 'last' in policy else len(rows)-1
    if 'last' in policy:
        edge=nodes[last+1]
        if any(n['start_tick']>=edge and n.get('lyric_index') is not None for n in v['quantized_notes']):
            raise ValueError('结束线后有已配唱词的音符。')
        trailing=[n for n in g['notes'] if n['start_tick']>=edge]
        if trailing and not policy.get('release'):raise ValueError('尾段含有未确认舍去的拨音。')
        for group,key in [(v,'quantized_notes'),(g,'notes'),(g,'attack_events')]:
            group[key]=[n for n in group.get(key,[]) if n['start_tick']<edge]
            for n in group[key]:
                if n.get('end_tick',0)>edge:n['end_tick']=edge
        if policy.get('release'):rows[last]['listening_expression']='自由延长'
    keep=[i for i in range(last+1) if i not in removed]
    if not keep or any(b<=a for a,b in zip(nodes,nodes[1:])):raise ValueError('听审后的小节顺序有误。')
    edges=[nodes[i] for i in keep]+[nodes[last+1]]
    dest=[edges[0]]
    for j,(a,b) in enumerate(zip(edges,edges[1:])):
        i=keep[j];row=rows[i];n,d=row['meter']
        alter=(a!=baseline[i]['start_tick'] or b!=baseline[i]['end_tick'] or row['meter']!=baseline[i]['meter'])
        if alter:row['listening_rebarred']=True
        length=round(n*4*PPQ/d) if alter and not row.get('pickup') else b-a
        if 'carry_from' in policy and i==last and b-a<length:length=b-a
        dest.append(dest[-1]+length)
        row.update(start_tick=a,end_tick=b,start_seconds=seconds.get(a,clock.seconds(a)) if (i in changed or a!=baseline[i]['start_tick']) else baseline[i]['start_seconds'],
                   number=j+1)
    result=[rows[i] for i in keep]
    for i,r in enumerate(result):
        r['end_seconds']=result[i+1]['start_seconds'] if i+1<len(result) else baseline[last]['end_seconds']
    points=set()
    for n in [*v['quantized_notes'],*g['notes'],*g.get('readable_harmony',[])]:
        points.update(t for t in (n.get('start_tick'),n.get('end_tick')) if isinstance(t,int))
    form=project.get('guitar_performance_edition') if use_edition else None
    if form:
        for b,measure in zip(baseline,form['measures']):
            for n in measure['notes']:
                t=b['start_tick']+n['at'];points.update([t,t+n['length']])
            points.update(b['start_tick']+h['at'] for h in measure['grips'])
    xs,ys=notation_map(edges,dest,points)
    def absolute(t):
        if t<xs[0]:return ys[0]+t-xs[0]
        if t>xs[-1]:return ys[-1]+t-xs[-1]
        return interpolate(t,xs,ys)
    if form:
        remap_edition(form,baseline,edges,dest,absolute,keep)
    # Include the source pulse and the observed attack at each moved boundary in the paper clock.
    from listening_meter_groups import resize_clock
    seconds.update({r['start_tick']:r['start_seconds'] for r in result})
    resize_clock(project,result,[],control=(xs,ys),observations=seconds)
    return result,moved


def remap_edition(form,old,edges,dest,convert,keep):
    """Move the already selected grips and picked strings; preserve every repeat visit."""
    from guitar_song_form import reading_blocks
    from guitar_performing_score import coverage
    source=form['measures']
    if len(source)!=len(old):raise ValueError('旧的吉他演奏表与听审小节数不符。')
    ms=[dict(notes=[],grips=[],editable=source[i]['editable']) for i in keep]
    for b,m in zip(old,source):
        for field in ['notes','grips']:
            for item in m[field]:
                t=b['start_tick']+item['at'];j=bisect_right(edges,t)-1
                if j<0 or j>=len(ms):continue
                start=round(convert(t));clone=dict(item,at=start-dest[j])
                if field=='notes':clone['length']=round(convert(min(edges[-1],t+item['length'])))-start
                ms[j][field].append(clone)
    edge_to_index={t:i for i,t in enumerate(edges)}
    for collection in ('groups','picking_sections'):
        for group in form.get(collection,[]):
            new=[]
            for s in group['starts']:
                e=s+group['length']
                original=[old[i]['start_tick'] for i in range(s,e)]+[old[e-1]['end_tick']]
                ids=[edge_to_index.get(t) for t in original]
                if None in ids or ids!=list(range(ids[0],ids[0]+len(ids))):
                    raise ValueError('已确认反复内部的划分改变，请核对各遍。')
                new.append(ids[0])
            group['starts']=new
    form['measures']=ms
    form['blocks'],form['route']=reading_blocks(len(ms),form['groups'])
    form['coverage']=coverage(form)
