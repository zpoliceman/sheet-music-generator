"""Realize surveyed chord choices on the existing plucking rhythm of an arrangement."""
from bisect import bisect_right
from collections import Counter, defaultdict
from functools import lru_cache
from itertools import product

from accompaniment_analysis import CHORD_TYPES, chord_name
from accompaniment_arrange import TUNING, grip_info
from guitar_capo import capo_at
from guitar_complete_grip_motion import locked_note_ids
from guitar_full_grips import diagram_name, full_entries, song_grip
from guitar_pop_chords import ChordPolicy, SpanIndex, split_capo_spans, tones
from guitar_song_form import source_digest
from guitar_variable_repeat import measure_timeline


@lru_cache(maxsize=1024)
def voicings(root, quality, bass, capo):
    basic=dict(song_grip(root,quality,bass,capo,compact=True))
    entries=[basic]+[h for _,h,_ in full_entries(root,quality,bass,capo,compact=True)]
    options={}
    for h in entries:
        if not h:continue
        pitches=[TUNING[s]+capo+f for s,f in h.items()]
        if set(p%12 for p in pitches)!=tones(root,quality)|{bass} or min(pitches)%12!=bass:continue
        options[tuple(sorted(h.items()))]=h
    return tuple(options.values())


def choose_grip(root,q,bass,capo,notes,key):
    for low in dict.fromkeys((bass,root)):
        options=voicings(root,q,low,capo)
        if options:break
    if not options:raise ValueError(f'无法生成与和弦相符的左手图 {root} {q} {capo}')
    played=Counter((n['string'],n['fret']) for n in notes)
    def cost(h):
        return (sum(num*(2 if s not in h else min(3,abs(h[s]-f))*.4) for (s,f),num in played.items())
                + max(h.values())*.65 + .35*(6-len(h)) + 1.6*(h!=options[0]))
    h=min(options,key=cost);info=grip_info(h)
    chord=dict(root_pc=root,quality=q,bass_pc=low,key=key)
    return dict(root=root,quality=q,bass=low,capo=capo,name=diagram_name(chord,capo,True),
                frets={str(s):f for s,f in h.items()},low=max(h),barre=info['barre'])


def locked(n,locks):
    return (n.get('id') in locks or n.get('role') not in ('harmony','bass')
            or any(n.get(k) for k in ('locked','_locked','lock_fingering','source_melody_id',
            'source_voice_id','source_backbone_section_id','voice_realization_group','melody_accent')))


def project_notes(notes, assignments, capo_for, locks, positions=()):
    """Keep strings, attack times and ringing lengths. Include overlapping fixed pitches when selecting frets."""
    position_starts=[p["tick"] for p in positions]
    adjustable={}
    starts=[a for a,b,g in assignments]
    for i,n in enumerate(notes):
        pos=bisect_right(starts,n['start_tick'])-1
        if pos<0 or locked(n,locks):continue
        a,b,g=assignments[pos]
        if n['start_tick']>=b or not g:continue
        allowed=tones(g['root'],g['quality'])|{g['bass']}
        if n['pitch_midi']%12 in allowed:continue
        adjustable[i]=g
    if not adjustable:return 0
    holds=defaultdict(list)
    for i,n in enumerate(notes):holds[n['start_tick']].append(i)
    index=SpanIndex([dict(start_tick=n['start_tick'],end_tick=n['end_tick'],i=i) for i,n in enumerate(notes)])
    done=set()
    for tick,indices in sorted(holds.items()):
        current=[i for i in indices if i in adjustable]
        if not current:continue
        end=max(notes[i]['end_tick'] for i in current)
        impacted=[r['i'] for r in index.between(tick,end)]
        fixed=[i for i in impacted if i not in adjustable or i in done]
        stops=sorted({tick,*(notes[i]['start_tick'] for i in fixed if tick<notes[i]['start_tick']<end)})
        old_grips={t:{notes[i]['string']:notes[i]['fret'] for i in fixed if notes[i]['start_tick']<=t<notes[i]['end_tick']} for t in stops}
        choices=[]
        for i in current:
            n=notes[i];g=adjustable[i];s=n['string'];capo=g['capo']; pcs=tones(g['root'],g['quality'])|{g['bass']}
            fs=[f for f in range(13) if (TUNING[s]+f+capo)%12 in pcs]
            if positions:
                idx=max(0,bisect_right(position_starts,tick)-1)
                held_positions=positions[idx:bisect_right(position_starts,n['end_tick']-1)]
                fs=[f for f in fs if all(f==0 or h['position']<=f+capo-capo_for(max(tick,h['tick']))<=h['position']+5
                                         for h in held_positions)]
            def score(f):
                bass_cost=3. if n['role']=='bass' and (TUNING[s]+f+capo)%12!=g['bass'] else 0.
                return abs(f-n['fret'])+.35*f+1.5*(g['frets'].get(str(s))!=f)+bass_cost
            choices.append(sorted([(score(f),f) for f in fs]))
        best=None
        for combo in product(*choices):
            value=sum(c for c,f in combo)
            if best and value>=best[0]:continue
            if all(grip_info({**old_grips[t],**{notes[i]['string']:f for i,(_,f) in zip(current,combo)
                    if notes[i]['end_tick']>t}}) is not None for t in stops):
                best=(value,combo)
        if best is None:raise ValueError(f'无法在保留拨弦和延音的条件下更换和弦，位置 {tick}')
        for i,(_,f) in zip(current,best[1]):
            n=notes[i];n['fret']=f;n['pitch_midi']=TUNING[n['string']]+capo_for(n['start_tick'])+f
            if 'finger' in n:n['finger']=grip_info({**old_grips[tick],**{notes[j]['string']:ff for j,(_,ff) in zip(current,best[1])}})['fingers'].get(n['string'],0)
        done.update(current)
    return len(done)


def arrange(project, *, performance_only=False):
    if project.get('harmony_v2'):
        return False
    current_digest=source_digest(project)
    if not performance_only and project.get('guitar_pop_arrangement',{}).get('version')==4 and project['guitar_pop_arrangement'].get('score_digest')==current_digest:
        return False
    guitar=project['arrangements']['guitar'];capo=lambda t:capo_at(guitar,t)
    policy=ChordPolicy(project);form=project.get('guitar_performance_edition')
    bound=bool(form and form.get('source')==source_digest(project))
    rows=guitar.get('readable_harmony') or project['shared_analysis'].get('arranged_harmony') or project['shared_analysis'].get('harmony',[])
    # Keep acoustic recognition in shared_analysis intact, including confidence and chroma.
    from accompaniment_analysis import SongClock
    clock=SongClock(project['accepted_vocal_project'])
    harmony=[dict(h) for h in split_capo_spans(rows,guitar,clock)]
    if not performance_only:guitar['readable_harmony']=harmony
    charts=split_capo_spans(guitar.get('fingering_diagrams',[]),guitar,clock)
    if not performance_only:guitar['fingering_diagrams']=charts
    from guitar_harmonic_rhythm import BarHarmony
    bars=measure_timeline(project)
    rhythm=BarHarmony(project,bars,harmony,charts,policy)
    harmony=rhythm.split(harmony,clock)
    charts=rhythm.split(charts,clock)
    if not performance_only:
        guitar.update(readable_harmony=harmony,fingering_diagrams=charts)
    notes=guitar['notes']
    index=SpanIndex(notes);hist=[];updated={};locks=locked_note_ids(guitar)
    common_grips={}
    def decide(a,b,r,q,low,next_chord,key,played):
        span=rhythm.target(a)
        if span:
            left,right,target=span
            nr,nq,nb,evidence=policy.select(left,right,*target,capo(a),None)
        else:
            nr,nq,nb,evidence=policy.select(a,b,r,q,low,capo(a),next_chord)
        grip=None
        if span or (r,q,low)!=(nr,nq,nb):
            if span:
                token=(id(rhythm),left,right,nr,nq,nb,capo(a))
                if token not in common_grips:
                    common_grips[token]=choose_grip(nr,nq,nb,capo(a),list(index.between(left,right)),key)
                grip=common_grips[token]
            else:
                grip=choose_grip(nr,nq,nb,capo(a),played,key)
            nb=grip['bass']
        hist.append(dict(at=a,end=b,capo=capo(a),before=[r,q,low],after=[nr,nq,nb],**evidence))
        return grip
    def process(rows,is_chart):
        assignments=[]
        for i,h in enumerate(rows):
            if h.get('root_pc') is None or h.get('name')=='N.C.':continue
            a,b=h['start_tick'],h['end_tick'];r,q,low=h['root_pc'],h['quality'],h['bass_pc']
            nx=rows[i+1] if i+1<len(rows) else {}
            following=(nx['root_pc'],nx['quality']) if nx.get('root_pc') is not None and nx.get('name')!='N.C.' and nx.get('quality') in CHORD_TYPES and nx['start_tick']==b else None
            key=h.get('key',{});ident=(a,b,r,q,low,following)
            if ident not in updated:
                updated[ident]=decide(a,b,r,q,low,following,key,[n for n in index.between(a,b) if n['start_tick']>=a])
            g=updated[ident]
            if is_chart and h.get('capo',capo(a))!=capo(a):
                g=g or choose_grip(r,q,low,capo(a),list(index.between(a,b)),key)
                h['capo']=capo(a)
            if g:
                r,q,low=g['root'],g['quality'],g['bass']
                name=chord_name(r,q,low,key)
                h.update(root_pc=r,quality=q,bass_pc=low)
                if is_chart:
                    hand={int(s):f for s,f in g['frets'].items()};info=grip_info(hand)
                    h.update(info,position=max(1,info['position']),frets=g['frets'],shape_name=g['name'],
                             sounding_name=name,simplified=False,omitted_pitch_classes=[])
                else:
                    h.update(name=name,identity=[r,q,low],bass_is_inversion=r!=low,pitch_classes=sorted(tones(r,q)))
                    if 'functional_root' in h:h['functional_root']=(r-key['tonic_pc'])%12
            assignments.append((a,b,g))
        return assignments
    changed=0
    if not performance_only:
        base=process(harmony,False);sung=process(charts,True)
        # A selected vocal diagram is the performing chord even where an older analysis window crosses it.
        by_start=sorted(set(t for a,b,g in base+sung for t in (a,b)));assignments=[]
        ii=jj=0
        for a,b in zip(by_start,by_start[1:]):
            while ii<len(base) and base[ii][1]<=a:ii+=1
            while jj<len(sung) and sung[jj][1]<=a:jj+=1
            row=next((v for v in (sung[jj:jj+1]+base[ii:ii+1]) if v[0]<=a<v[1]),None)
            if row:assignments.append((a,b,row[2]))
        changed=project_notes(notes,assignments,capo,locks,guitar.get("hand_positions",[]))
    if bound:
        bars=measure_timeline(project);ms=form['measures']
        from copy import deepcopy
        # Old editions have independent performance TAB and reuse the first pass verbatim.
        # Select once for each shared block and explicitly copy it to every identical visit.
        shared={}
        for block in form['blocks']:
            for start in block['starts'][1:]:
                for off in range(block['length']):
                    lead=block['starts'][0]+off;rep=start+off
                    if ms[lead]==ms[rep]:shared[rep]=lead
        perf_notes=[];links=[];parts=[]
        for i,m in enumerate(ms):
            start=bars[i]['start_tick'];limit=bars[i]['end_tick']-start
            entries=[]
            for j,item in enumerate(m['grips']):
                stop=m['grips'][j+1]['at'] if j+1<len(m['grips']) else limit
                interval=dict(start_tick=start+item['at'],end_tick=start+stop)
                for part in split_capo_spans([interval],guitar):
                    entries.append({**item,'at':part['start_tick']-start})
            m['grips']=entries
        performance_rows=[]
        for i,m in enumerate(ms):
            for j,item in enumerate(m['grips']):
                a=bars[i]['start_tick']+item['at']
                end=bars[i]['start_tick']+m['grips'][j+1]['at'] if j+1<len(m['grips']) else bars[i]['end_tick']
                g=item['grip']
                performance_rows.append(dict(start_tick=a,end_tick=end,root_pc=g['root'],quality=g['quality'],bass_pc=g['bass']))
        rhythm=BarHarmony(project,bars,performance_rows,[],policy)
        allg=[(i,h) for i,m in enumerate(ms) for h in m['grips']]
        for j,(i,x) in enumerate(allg):
            if i in shared:continue
            start=bars[i]['start_tick'];a=start+x['at'];b=(start+allg[j+1][1]['at'] if j+1<len(allg) and allg[j+1][0]==i else bars[i]['end_tick'])
            g=x['grip'];nx=allg[j+1][1]['grip'] if j+1<len(allg) else None
            play=[dict(string=n['string'],fret=n['fret']) for n in ms[i]['notes'] if a<=start+n['at']<b]
            grip=decide(a,b,g['root'],g['quality'],g['bass'],(nx['root'],nx['quality']) if nx else None,{},play)
            if g['capo']!=capo(a):
                grip=grip or choose_grip(g['root'],g['quality'],g['bass'],capo(a),play,{})
            if grip:x['grip']=grip
            parts.append((a,b,grip))
        for i,m in enumerate(ms):
            for n in m['notes']:
                t=bars[i]['start_tick']+n['at']
                orig=next((v for v in index.between(t,t+1) if v['start_tick']==t and v['string']==n['string']),None)
                preserve=orig and locked(orig,locks)
                role='instrumental_melody' if preserve or i in shared else ('bass' if n['string']>=5 else 'harmony')
                perf_notes.append(dict(start_tick=t,end_tick=t+n['length'],string=n['string'],fret=n['fret'],pitch_midi=n['pitch'],role=role))
                links.append(n)
        changed+=project_notes(perf_notes,parts,capo,set())
        for n,v in zip(links,perf_notes):n.update(pitch=v['pitch_midi'],fret=v['fret'])
        for measure in ms:
            kept=[]
            for entry in measure['grips']:
                identity=lambda g:(g['root'],g['quality'],g['bass'],g['capo'])
                if not kept or identity(kept[-1]['grip'])!=identity(entry['grip']):
                    kept.append(entry)
            measure['grips']=kept
        for rep,lead in sorted(shared.items()):ms[rep]=deepcopy(ms[lead])
        from guitar_performing_score import coverage,verify_strings
        verify_strings(form,bars,guitar);form['coverage']=coverage(form);form['source']=source_digest(project)
    if not performance_only:
        project['guitar_pop_arrangement']=dict(version=4,score_digest=source_digest(project),
                                              decisions=hist,revoiced_notes=changed)
    return True
