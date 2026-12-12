"""Choose sustainable guitar harmony across a bar, retaining genuine phrase cadences."""
from bisect import bisect_right
from collections import defaultdict
from guitar_pop_chords import SpanIndex, tones
from guitar_capo import capo_at


class BarHarmony:
    def __init__(self, project, bars, rows, diagrams, policy):
        guitar=project['arrangements']['guitar']
        sections=project['shared_analysis'].get('sections',[])
        changes=guitar.get('configuration',{}).get('capo_segments',[])
        sources=[SpanIndex([r for r in entries if r.get('root_pc') is not None and r.get('name')!='N.C.']) for entries in (diagrams,rows)]
        selected = {}
        self.spans=[]
        for bar in bars:
            start,end=bar['start_tick'],bar['end_tick']
            beat=1920/bar['meter'][1]
            materials=[list(index.between(start,end)) for index in sources]
            cuts={max(start,min(end,t)) for entries in materials for r in entries for t in (r['start_tick'],r['end_tick'])}
            cuts=sorted({start,end,*cuts})
            raw=[]
            evidence=[]
            for a,b in zip(cuts,cuts[1:]):
                h=next((r for entries in materials for r in entries if r['start_tick']<=a<r['end_tick']),None)
                if not h:continue
                evidence.append((a,b,h))
                ident=(h['root_pc'],h['quality'],h.get('bass_pc',h['root_pc']))
                if raw and raw[-1][2]==ident and raw[-1][1]==a:
                    raw[-1]=(raw[-1][0],b,ident)
                else:raw.append((a,b,ident))
            if len(evidence)<2:continue
            cadence = any(s.get('kind') == 'vocal' and s['end_tick']-s['start_tick'] >= 4*(end-start)
                          and start < s['end_tick'] <= end+beat for s in sections)
            sustained = all(b-a >= .85*beat for a,b,_ in raw)
            # A dense source bar already destined for one sustained chord must not
            # acquire an extra change just because two colour names reduce alike.
            if len(raw) == 1 or (sustained and (len(raw) == 2 or (len(raw) == 3 and cadence))):
                full = end-start == bar['meter'][0]*beat and not bar.get('pickup')
                if not full or bar['meter'][0] not in (3,4) or not hasattr(policy, 'select'):
                    continue
                projected = []
                for i,(a,b,row) in enumerate(evidence):
                    # Colour selection is evaluated on each original evidence window,
                    # including adjacent rows bearing the same chord name.
                    left,right=row['start_tick'],row['end_tick']
                    h=(row['root_pc'],row['quality'],row.get('bass_pc',row['root_pc']))
                    following = evidence[i+1][2] if i+1 < len(evidence) else None
                    next_chord = ((following['root_pc'],following['quality'])
                                  if following and following['start_tick'] == right else None)
                    token=(left,right,h,capo_at(guitar,left),next_chord)
                    if token not in selected:
                        selected[token]=tuple(policy.select(left,right,*h,token[3],next_chord)[:3])
                    choice=selected[token]
                    if projected and projected[-1][1] == a and projected[-1][2] == choice:
                        projected[-1] = (projected[-1][0],b,choice)
                    else:
                        projected.append((a,b,choice))
                offsets = [(a-start)/beat for a,_,_ in projected]
                if bar['meter'][0] == 4:
                    if len(offsets) == 1 or offsets in ([0,2], [0,3]) or (cadence and offsets == [0,1,2]):
                        continue
                elif offsets != [0,1,2] or projected[0][2] != projected[-1][2]:
                    continue
                raw = projected
            # For a sustained half-bar harmony retain its beat; filter passing quarter-beat labels.
            midpoint=(end+start)//2
            divisions={start,end}
            if any(a==midpoint and b-a>=1.75*beat for a,b,h in raw) and any(b==midpoint and b-a>=1.75*beat for a,b,h in raw):
                divisions.add(midpoint)
            divisions.update(s['start_tick'] for s in changes if start<s['start_tick']<end and capo_at(guitar,s['start_tick']-1)!=capo_at(guitar,s['start_tick']))
            divisions=sorted(divisions)
            for a,b in zip(divisions,divisions[1:]):
                durations=defaultdict(float)
                for l,r,h in raw:
                    if l<b and a<r:durations[h]+=min(r,b)-max(l,a)
                if not durations:continue
                windows=list(policy.windows.between(a,b))
                def weight(h):
                    pcs=tones(h[0],h[1])
                    support=0.
                    for w in windows:
                        dt=min(w['end_tick'],b)-max(w['start_tick'],a)
                        mid=w.get('harmonic_mid_chroma') or w.get('chroma') or [0]*12
                        bass=w.get('bass_chroma') or [0]*12
                        support+=dt*(sum(mid[i] for i in pcs)/len(pcs)+bass[h[2]]*.45)
                    return durations[h]+support*1.5
                h=max(durations,key=weight)
                self.spans.append((a,b,h))
        self.starts=[s[0] for s in self.spans]
        self.edges=sorted({t for a,b,h in self.spans for t in (a,b)})

    def target(self,t):
        i=bisect_right(self.starts,t)-1
        if i>=0 and t<self.spans[i][1]:return self.spans[i]

    def split(self,rows,clock):
        result=[]
        for row in rows:
            a,b=row['start_tick'],row['end_tick']
            cuts=[a,*self.edges[bisect_right(self.edges,a):bisect_right(self.edges,b-1)],b]
            for left,right in zip(cuts,cuts[1:]):
                h=dict(row,start_tick=left,end_tick=right)
                for name,t in [('start_seconds',left),('end_seconds',right)]:
                    if name in h:h[name]=clock.seconds(t)
                if left!=a and 'id' in h:h['id']=f"{h['id']}.beat{left}"
                result.append(h)
        return result
