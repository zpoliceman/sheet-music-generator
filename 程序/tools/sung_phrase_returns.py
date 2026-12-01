"""Locate complete returning vocal phrases using the recording and the written vocal line."""
from bisect import bisect_right
import numpy as np

from guitar_capo import capo_at
from similar_accompaniment import FIRST_PASS_POLICY, sung_lines


def normalized(rows):
    norms = np.linalg.norm(rows, axis=-1, keepdims=True)
    return rows / np.maximum(norms, 1.e-9)


def features(project, bars):
    voice = project['accepted_vocal_project']
    shared = project['shared_analysis']
    guitar = project['arrangements']['guitar']
    starts = [b['start_tick'] for b in bars]
    n = len(bars)
    melody = np.zeros((n, 4, 12))
    sound = np.zeros((n, 2, 12))
    def deposit(array, a, b, value):
        i = max(0, bisect_right(starts, a)-1)
        while i < n and starts[i] < b:
            length = bars[i]['end_tick']-starts[i]
            for j in range(array.shape[1]):
                left = starts[i]+j*length/array.shape[1]
                right = left+length/array.shape[1]
                dt = max(0, min(b,right)-max(a,left))
                if dt:
                    array[i,j] += dt*value
            i += 1
    for note in voice['quantized_notes']:
        if note.get('grace') or note.get('role') != 'main':
            continue
        values = np.zeros(12)
        values[note['pitch_midi']%12] = 1.
        deposit(melody,note['start_tick'],note['end_tick'],values)
    for w in shared.get('harmony_windows', []):
        chroma = w.get('harmonic_mid_chroma') or w.get('chroma')
        if chroma:
            values = np.array(chroma)
            deposit(sound,w['start_tick'],w['end_tick'],values-values.mean())
    key_changes = shared.get('notation',{}).get('key_segments') or voice.get('notation',{}).get('key_segments',[])
    def key(t):
        return next((str(k.get('key')) for k in reversed(key_changes) if k['start_tick']<=t),None)
    def setup(b):
        a,z=b['start_tick'],b['end_tick']-1
        return (tuple(b['meter']),z-a,capo_at(guitar,a),capo_at(guitar,z),key(a),key(z))
    # Instrumental interludes and identifiable countermelodies have their own guitar part.
    protected = set()
    for note in guitar['notes']:
        if note.get('source_melody_id') or note.get('role') in ('instrumental_melody','countermelody'):
            protected.add(max(0,bisect_right(starts,note['start_tick'])-1))
    return starts, normalized(melody), normalized(sound), [setup(b) for b in bars], protected


def whole_phrase_candidates(project, bars):
    lines = sung_lines(project['accepted_vocal_project'])
    if len(lines)<4:return []
    starts,melody,sound,setup,protected = features(project,bars)
    n=len(bars)
    repeated={line[2] for line in lines if line[2] and sum(other[2]==line[2] for other in lines)>1}
    result=[]
    for lag in range(4,n-3):
        size=n-lag
        compatible=np.array([setup[i]==setup[i+lag] for i in range(size)])
        acoustic=(sound[:-lag]*sound[lag:]).sum(-1).mean(-1)
        v1,v2=melody[:-lag],melody[lag:]
        active=(v1.any(-1)|v2.any(-1))
        melodic=(v1*v2).sum(-1).sum(-1)/np.maximum(1,active.sum(-1))
        # Evidence is counted once per independent line. Compare in musical beats even when words differ.
        pairs=[]
        for k,(t,z,word,contour,idx) in enumerate(lines):
            i=bisect_right(starts,t)-1
            if not 0<=i<size:continue
            dur=bars[i]['end_tick']-starts[i]
            predicted=starts[i+lag]+(t-starts[i])
            cand=[(abs(u-predicted),j) for j,(u,end,second,_,_) in enumerate(lines)
                  if j>k and abs(u-predicted)<=.31*dur]
            if not cand:continue
            delta,j=min(cand)
            u,end,second,_,idx2=lines[j]
            same=bool(word and word==second)
            if not same and min(z-t,end-u)<.48*max(z-t,end-u):continue
            # Put a pickup in its own bar only when most of the phrase is sung there.
            entry=i+int(t-starts[i]>.57*dur)
            stop=min(size,max(entry+1,bisect_right(starts,z-dur*.30)))
            if entry>=size:continue
            a=float(np.mean(acoustic[entry:stop]))
            m=float(np.mean(melodic[entry:stop]))
            good=(a>=.28 and m>=.38) or (a>=.39 and m>=.27) or (same and (m>=.32 or a>=.43))
            if good:pairs.append((k,j,entry,stop,same,a,m,idx,idx2))
        for pos,first in enumerate(pairs):
            run=[first]
            for p in pairs[pos+1:]:
                prev=run[-1]
                if p[0]-prev[0]>2 or p[1]-prev[1]!=p[0]-prev[0] or p[2]-prev[3]>2:break
                run.append(p)
            if len(run)<2:continue
            for lastpos in range(len(run)-1,0,-1):
                tail=run[lastpos]; a=first[2]; z=tail[3]
                if tail[0]+1<len(lines) and tail[1]+1<len(lines):
                    t=lines[tail[0]+1][0]; u=lines[tail[1]+1][0]
                    i=min(n-1,bisect_right(starts,t)-1)
                    near=i+int(t-starts[i]>.57*(bars[i]['end_tick']-starts[i]))
                    if z<=near<=z+1 and i+lag<n and abs((u-t)-(starts[i+lag]-starts[i]))<.32*(bars[i]['end_tick']-starts[i]):
                        z=near
                # Keep a local extra beat or a separate instrumental ending in its own house.
                stop=next((j for j in range(a,min(z,size)) if not compatible[j]),None)
                paired=run[:lastpos+1]
                if stop is not None:
                    z=stop
                    paired=[p for p in paired if p[2]<z and p[3]<=z+1]
                    if len(paired)<2:continue
                length=z-a
                if length<4 or length>lag or z>size or not compatible[a:z].all():continue
                # The two ends must be supported by actual phrases; a couple of coincident bars cannot seed a return.
                count=len(paired)
                aa=float(acoustic[a:z].mean()); mm=float(melodic[a:z].mean())
                exact=sum(p[4] for p in paired)
                if (aa<.38 or mm<.36) and not (exact>=2 and aa>=.25 and mm>=.29):continue
                if length==4 and (exact<2 or lag>12):continue
                if any((j in protected or j+lag in protected) and (not active[j].any() or acoustic[j]<.47 or melodic[j]<.35) for j in range(a,z)):continue
                if np.any((acoustic[a:z]<-.12)&(melodic[a:z]<.22)):continue
                gap=lag-length; b=a+lag
                method='repeat' if not gap else 'volta' if gap<=4 and b+length<n else 'ds'
                if method=='ds' and b+length>=n:continue
                # A single strong return spanning a complete verse and refrain is easier to follow
                # than two weaker matches between similar opening or closing lines.
                strength=min(1.,.25+.45*aa+.45*mm+.10*exact/count)
                rivals=sum(not p[4] and (lines[p[0]][2] in repeated or lines[p[1]][2] in repeated) for p in paired)
                gain=(length/4)*strength-.48-.07*max(0,gap/4-1)+min(exact,6)*.12-.13*rivals
                if gain<=0:continue
                evidence=dict(version=4,valid=True,policy=FIRST_PASS_POLICY, basis='complete_vocal_phrases',guitar_source='first_performance',
                              paired_lyric_lines=[[p[7],p[8]] for p in paired],
                              acoustic_cosine=round(aa,3),melody_cosine=round(mm,3),variant_regions=0,
                              continuous_return_seconds=bars[b+length-1]['end_seconds']-bars[b]['start_seconds'],
                              reading_gain=gain)
                result.append(dict(first=a+1,second=b+1,last=b+length,length=length,method=method,
                                   second_ending_last=b+length+1 if method=='volta' else None,
                                   reading_gain=gain,phrase_reuse_assessment=evidence))
                break
    from aligned_sung_returns import aligned_returns
    from guitar_repeat_readability import select_candidates
    prior=select_candidates(result,n)
    accepted={(c['first']+i,c['second']+i) for c in prior for i in range(c['length'])}
    result.extend(aligned_returns(project,bars,lines,(starts,melody,sound,setup,protected),accepted))
    return result
