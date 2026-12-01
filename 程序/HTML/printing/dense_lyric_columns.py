"""Place independent lyric centres under a shared guitar and melody clock."""
from collections import defaultdict, deque
from math import sqrt
from .proportional import boundary_padding

def dense_row(units,paper_width,font,word_factor):
    width=paper_width/font-36
    # Every directed edge is a lower bound on the distance from its first
    # node to its second. A word can slide under its note in either direction.
    edges=[[]]
    weights=[0.]
    def node(weight):
        edges.append([]);weights.append(weight)
        return len(edges)-1
    def space(a,b,gap):
        edges[a].append((b,gap))

    prior={}
    measures=[]
    words=[]
    weight=0.
    left=0
    for i,u in enumerate(units):
        clock=u.get('source_clock_points',u['clock_points'])
        ink=defaultdict(dict)
        for band,items in u['bands'].items():
            for col,(lo,hi) in items.items():
                t=clock[col];a,b=ink[t].get(band,(lo,hi))
                ink[t][band]=min(a,lo),max(b,hi)
        left_pad=boundary_padding(units[i-1] if i else {},u)[1]
        right_pad=boundary_padding(u,units[i+1] if i+1<len(units) else {})[0]
        ticks={}; end_guards=[]
        previous=left; last=0
        for t in sorted({0,u['time_duration'],*clock.values()}):
            duration=sqrt((t-last)/480)
            weight+=duration
            n=node(weight);ticks[t]=n
            space(previous,n,4*duration if t else 3.)
            for band,(lo,hi) in ink[t].items():
                # Padded text and octave-dot boxes leave room to tighten the
                # clearance between marks without changing a printed glyph.
                padding=0.
                if band.endswith('_lyric'):padding=1.6
                elif band.endswith('_note'):padding=1.
                lo=min(0.,lo+padding);hi=max(0.,hi-padding)
                mark=n
                if band.endswith('_lyric'):
                    lo*=word_factor;hi*=word_factor
                    slide=max(0.,min(-lo,hi)-1.8)
                    mark=node(weight)
                    space(n,mark,-slide);space(mark,n,-slide)
                    words.append((i,band,t,n,mark))
                clearance=4.5 if band.endswith('spacing') else 1.2
                if band in prior:
                    old,r=prior[band];space(old,mark,r+clearance-lo)
                space(0,mark,4-lo)
                if 'string' in band or band.endswith('_note'):
                    space(left,mark,left_pad-lo)
                    end_guards.append((mark,hi+right_pad))
                prior[band]=(mark,hi)
            previous=n;last=t
        right=node(weight)
        space(previous,right,2.)
        for mark,guard in end_guards:space(mark,right,guard)
        measures.append((left,ticks,right))
        left=right
    finish=node(weight);space(left,finish,6.)
    for mark,hi in prior.values():space(mark,finish,hi+4.)
    distances=[-float('inf')]*len(edges);distances[0]=0.
    queue=deque([0]);waiting={0}
    while queue:
        a=queue.popleft();waiting.remove(a)
        for b,gap in edges[a]:
            x=distances[a]+gap
            if x<=distances[b]+1e-8:continue
            if x>width:return None
            distances[b]=x
            if b not in waiting:queue.append(b);waiting.add(b)
    if weight<=0:return None
    extra=(width-distances[finish])/weight
    pos=[x+w*extra for x,w in zip(distances,weights)]
    rows=[];origins=[pos[t[0]] for _,t,_ in measures]
    for i,(u,(edge,ticks,right)) in enumerate(zip(units,measures)):
        start=origins[i];end=origins[i+1] if i+1<len(units) else pos[right]
        by_tick={t:pos[n]-start for t,n in ticks.items()}
        clock=u.get('source_clock_points',u['clock_points'])
        rows.append({**u,'width':end-start,'time_scale':(end-start)/u['time_duration'],
            'row_left_gutter':origins[0],'row_right_gutter':pos[finish]-pos[left],
            'packed_columns':True,'packed_edge':pos[edge]-start,'packed_ticks':by_tick,
            'positions':{col:by_tick[t] for col,t in clock.items()},'horizontal_ratio':1.,
            'printed_x_scale':font,'word_layout':{},'bands':dict(u['bands'])})
    for i,band,t,n,mark in words:
        u=rows[i];clock=u.get('source_clock_points',u['clock_points'])
        if band not in u['word_layout']:
            u['word_layout'][band]={};u['bands'][band]=dict(u['bands'][band])
        shift=pos[mark]-pos[n]
        for col,(lo,hi) in list(u['bands'][band].items()):
            if clock[col]!=t:continue
            u['word_layout'][band][col]=(word_factor,shift)
            u['bands'][band][col]=(lo*word_factor+shift,hi*word_factor+shift)
    return rows
