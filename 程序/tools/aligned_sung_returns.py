"""Compare the syllables inside returning phrases on the shared recording clock."""
from bisect import bisect_right
from collections import defaultdict
from difflib import SequenceMatcher
from statistics import median
import numpy as np
from similar_accompaniment import FIRST_PASS_POLICY


def accompaniment_profiles(project,bars):
    """Measure the harmonic bed, attack pulse, strokes and independent guitar phrases."""
    from similar_accompaniment import guitar_features
    guitar=project['arrangements']['guitar']
    if not guitar.get('readable_harmony') or not guitar.get('fingering_diagrams'):
        return []
    rows=guitar_features(project,bars)
    lead=[[] for _ in bars]
    starts=[b['start_tick'] for b in bars]
    from bisect import bisect_right
    for note in guitar['notes']:
        if not (note.get('source_melody_id') or note.get('role') in ('instrumental_melody','countermelody')):continue
        i=bisect_right(starts,note['start_tick'])-1
        if 0<=i<len(bars):
            lead[i].append((note['start_tick']-starts[i],note['end_tick']-note['start_tick'],note.get('pitch_midi')))
    result=[]
    for row,melody in zip(rows,lead):
        roots=tuple(next((chord[0] for tick,chord in reversed(row[4]) if tick<=row[1]*i/4),None) for i in range(4))
        result.append((roots,row[8],bool(row[6]),tuple(sorted(melody))))
    return result


def bar_agreement(left,right):
    roots=sum(a==b and a is not None for a,b in zip(left[0],right[0]))/4
    attacks=len(left[1]&right[1])/max(1,len(left[1]|right[1]))
    distinct_lead=left[3]!=right[3] and max(len(left[3]),len(right[3]))>=2
    return roots,attacks,left[2]==right[2],distinct_lead



def syllable_rows(voice, lines):
    notes = defaultdict(list)
    for note in voice.get('quantized_notes', []):
        if note.get('role') == 'main' and note.get('lyric_index') is not None and note.get('pitch_midi') is not None:
            notes[note['lyric_index']].append(note)
    rows = defaultdict(list)
    for i,ch in enumerate(voice.get('lyrics', {}).get('characters', [])):
        values = notes.get(ch.get('index',i))
        if values:
            first = min(values, key=lambda n:n['start_tick'])
            rows[ch['line_index']].append((ch['text'].casefold(), first['start_tick'], first['pitch_midi']))
    return [rows[row[4]] for row in lines]


def syllable_pairs(left, right, same_words):
    if same_words:
        matching = SequenceMatcher(None,[s[0] for s in left],[s[0] for s in right],autojunk=False)
        return [(left[a+i],right[b+i]) for a,b,n in matching.get_matching_blocks() for i in range(n)]
    if abs(len(left)-len(right)) > 2:
        return []
    # Verse lyrics may change. Pair syllables in order, allowing a missing onset.
    if len(left)==len(right):
        return list(zip(left,right))
    return [(a,b) for a,b in zip(reversed(left),reversed(right))][::-1]


def aligned_returns(project,bars,lines,feature_data,accepted=()):
    starts,melody,sound,setup,protected=feature_data
    syllables=syllable_rows(project['accepted_vocal_project'],lines)
    count=len(bars)
    profiles=accompaniment_profiles(project,bars)
    if not profiles:return []
    accepted=set(accepted)
    def position(tick):
        i=max(0,min(count-1,bisect_right(starts,tick)-1))
        return i+(tick-starts[i])/(bars[i]['end_tick']-starts[i])
    candidates=[]
    for step in range(2,len(lines)-1):
        # Runs follow the same lyric order on both visits. A longer or shorter ending
        # stops the run even when its first words happen to agree.
        evidence=[]
        for i in range(len(lines)-step):
            j=i+step
            first,second=lines[i][2],lines[j][2]
            same=bool(first and first==second)
            truncated=(not same and min(len(first),len(second))>=2 and
                       (first.startswith(second) or second.startswith(first)) and
                       min(len(first),len(second))<.75*max(len(first),len(second)))
            pairs=syllable_pairs(syllables[i],syllables[j],same)
            if not pairs or truncated:
                evidence.append(None)
                continue
            shifts=[position(y[1])-position(x[1]) for x,y in pairs]
            lag=round(median(shifts))
            if lag<4 or lag>=count:
                evidence.append(None)
                continue
            tight=sum(abs(v-lag)<=.31 for v in shifts)
            pitches=sum(min((x[2]-y[2])%12,(y[2]-x[2])%12)<=2 for x,y in pairs)
            strong=(tight>=max(1,.55*len(pairs)) and pitches>=.55*len(pairs))
            # Identical words whose whole line is delayed are only a bridge between
            # independently aligned neighbouring phrases, never a stand-alone seed.
            evidence.append((lag,same,strong,median(shifts),len(pairs),tight>=.75*len(pairs)))
        lags={item[0] for item in evidence if item and item[2]}
        for lag in lags:
            guitar=[bar_agreement(f,h) for f,h in zip(profiles[:-lag],profiles[lag:])]
            acoustic=(sound[:-lag]*sound[lag:]).sum(-1).mean(-1)
            x,y=melody[:-lag],melody[lag:]
            active=(x.any(-1)|y.any(-1))
            melodic=(x*y).sum(-1).sum(-1)/np.maximum(1,active.sum(-1))
            def link(i):
                e=evidence[i]
                if e is None:return False
                if e[0]==lag and e[2]:return True
                if e[1] and abs(e[3]-lag)<=1.65:return True
                return (e[0]==lag and e[5] and 0<i<len(evidence)-1 and
                        all(n and n[0]==lag and n[2] for n in (evidence[i-1],evidence[i+1])))
            start=0
            while start<len(evidence):
                if not link(start):
                    start+=1
                    continue
                stop=start+1
                while stop<len(evidence) and link(stop):stop+=1
                a,b=start,stop
                while a<b and not (evidence[a][0]==lag and evidence[a][2]):a+=1
                while b>a and not (evidence[b-1][0]==lag and evidence[b-1][2]):b-=1
                start=stop
                if b-a<2:continue
                first=round(position(lines[a][0]))
                if first<0 or first+lag>=count:continue
                # Use the bar containing the next pickup as the start of its ending.
                # A brief lead-in or hold must not displace the subsequent refrain.
                def ending(last):
                    release=position(lines[last-1][1])
                    if last<len(lines) and last+step<len(lines):
                        next_left=position(lines[last][0])
                        next_right=position(lines[last+step][0])-lag
                        if abs(next_left-next_right)<.85 and release-1<=next_left<=release+3:
                            return int(min(next_left,next_right)+.00001)
                    return round(release)
                end=ending(b)
                def candidate(last,end,excerpt=False):
                    size=end-first
                    if size<5 or size>lag or end+lag>count:return
                    measures=guitar[first:end]
                    root_share=sum(m[0] for m in measures)/size
                    pulse_share=sum(m[1] for m in measures)/size
                    if root_share<.67 or pulse_share<.67 or not all(m[2] for m in measures):return
                    if any(m[3] and (i+1,i+lag+1) not in accepted for i,m in enumerate(measures,first)):return
                    subset=evidence[a:last]
                    exact=sum(e[1] for e in subset)
                    strong=sum(e[2] and e[0]==lag for e in subset)
                    if strong<2 or strong<.55*len(subset):return
                    aa=float(acoustic[first:end].mean());mm=float(melodic[first:end].mean())
                    if aa<.38 or mm<.32 or (not exact and (len(subset)<3 or aa<.61 or mm<.43)):return
                    if any(setup[k]!=setup[k+lag] or ((k in protected or k+lag in protected) and
                           (not active[k].any() or acoustic[k]<.47 or melodic[k]<.35)) for k in range(first,end)):return
                    if np.any((acoustic[first:end]<-.12)&(melodic[first:end]<.22)):return
                    gap=lag-size
                    method='repeat' if not gap else 'volta' if gap<=max(4,min(10,size//4)) and end+lag<count else 'ds'
                    if method=='ds' and end+lag==count:return
                    gain=size/4*min(1.,.28+.45*aa+.45*mm+.10*exact/len(subset))-.48-(.07*min(7,max(0,gap/4-1)) if excerpt else .07*max(0,gap/4-1))+min(exact,6)*.12
                    if gain<=0:return
                    ev=dict(version=5,valid=True,policy=FIRST_PASS_POLICY,basis='aligned_syllables_and_recorded_phrase',guitar_source='first_performance',
                            paired_lyric_lines=[[lines[k][4],lines[k+step][4]] for k in range(a,last)],
                            same_text_lines=exact,aligned_lines=strong,root_agreement=round(root_share,3),attack_agreement=round(pulse_share,3),acoustic_cosine=round(aa,3),melody_cosine=round(mm,3),variant_regions=0,
                            continuous_return_seconds=bars[end+lag-1]['end_seconds']-bars[first+lag]['start_seconds'],reading_gain=gain)
                    candidates.append(dict(first=first+1,second=first+lag+1,last=end+lag,length=size,method=method,
                                           second_ending_last=(min(count,max(end+lag+1,min(end+lag+gap,int(position(lines[last+step][1]))+1))) if last+step<len(lines) else end+lag+1) if method=='volta' else None,
                                           reading_gain=gain,phrase_reuse_assessment=ev,excerpt_only=excerpt))
                candidate(b,end)
                # Keep returning sung phrases up to a distinct instrumental fill. Move the
                # boundary to the preceding complete lyric line, preserving the entire fill.
                for i in range(first,min(end,len(guitar))):
                    if guitar[i][3] and (i+1,i+lag+1) not in accepted:
                        tail=b
                        while tail>a+1 and ending(tail)>i:tail-=1
                        if tail>=a+2:candidate(tail,ending(tail))
                        break
                # A shortened final refrain diverges into a different cadence. Keep its
                # transition sentence in the coda so the jump occurs between whole lines.
                suffix=b
                while suffix>a and evidence[suffix-1][1]:suffix-=1
                if b-suffix>=2:
                    a=suffix
                    first=round(position(lines[a][0]))
                    shortened=(b+step<len(lines) and lines[b+step][2] in
                               {line[2] for line in lines[b+1:min(b+12,b+step)]})
                    last=b-1 if shortened and b-a>=3 else b
                    for boundary in range(last,a+1,-1):
                        candidate(boundary,ending(boundary),True)
    return candidates
