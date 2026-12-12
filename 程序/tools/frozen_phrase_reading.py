"""从冻结的吉他实弹中选纸面返回路线。每一遍人声独立排版。"""
from bisect import bisect_left,bisect_right
from collections import defaultdict
from math import ceil
from typing import NamedTuple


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


def _bar_harmony_keys(project, bars):
    """Include the chord already sounding at the left edge of each bar."""
    harmony = project['arrangements']['guitar']['readable_harmony']
    return [tuple((max(0, h['start_tick'] - bar['start_tick']), min(bar['end_tick'], h['end_tick']) - bar['start_tick'],
                   h['root_pc'], h['quality'], h['bass_pc'])
                  for h in harmony if h.get('root_pc') is not None and h.get('name') != 'N.C.'
                  and h['start_tick'] < bar['end_tick'] and bar['start_tick'] < h['end_tick'])
            for bar in bars]


def _printed_keys(project, bars):
    from guitar_capo import capo_at
    from guitar_performance_actions import repeat_signature

    guitar = project['arrangements']['guitar']
    capos = guitar.get('configuration', {}).get('capo_segments', [])
    clocks = [(tuple(b['meter']), b['end_tick']-b['start_tick'], bool(b.get('pickup')),
               capo_at(guitar, b['start_tick']),
               tuple((s['start_tick']-b['start_tick'], capo_at(guitar, s['start_tick'])) for s in capos
                     if b['start_tick'] < s['start_tick'] < b['end_tick'])) for b in bars]
    chords = _bar_harmony_keys(project, bars)
    gestures = [repeat_signature(project,b) for b in bars]
    measures = project['harmony_v2'].get('measures')
    if measures is None:
        return list(zip(clocks, chords, gestures))
    grips = [tuple((e['at'], e['end_at'], e['capo'],
                    tuple(e['frets'].get(str(s), e['frets'].get(s, -1)) for s in range(6,0,-1)))
                   for e in m['events']) for m in measures]
    if len(grips) != len(chords):
        raise ValueError('和声小节与印刷路线的小节数不同')
    return list(zip(clocks, chords, grips, gestures))


class BarMusic(NamedTuple):
    notes: tuple
    protected: bool
    vocal_picking: bool
    attacks: tuple
    rings_in: bool
    rings_out: bool


def performance_material(project, bars):
    """Compare sounding notes for reviewed/locked bars; retain crossings on both sides of a jump."""
    from harmony_v2_playability import protected_indices
    from reviewed_guitar_picking import verified_reviews

    guitar = project['arrangements']['guitar']
    fixed = protected_indices(project)
    reviews = verified_reviews(project)
    material = []
    for bar in bars:
        a, z = bar['start_tick'], bar['end_tick']
        ns = [(i,n) for i,n in enumerate(guitar['notes']) if n['start_tick'] < z and a < n['end_tick']]
        played = tuple(sorted((n['start_tick']-a,n['end_tick']-a,n['string'],n['fret'],
                               n['pitch_midi'],n.get('velocity',80)) for _,n in ns))
        protected = any(i in fixed for i,_ in ns) or any(r['start_tick'] < z and a < r['end_tick'] for r in reviews)
        vocal = bool(ns) and all(n.get('role') in ('bass','harmony') and n.get('section')=='vocal' for _,n in ns)
        onsets = tuple(sorted({n['start_tick']-a for _,n in ns if n['start_tick'] >= a}))
        material.append(BarMusic(played, protected, vocal, onsets,
                                 any(n['start_tick'] < a for _,n in ns), any(n['end_tick'] > z for _,n in ns)))
    return material


def reconcile_harmony_candidates(project, bars, candidates, signatures=None):
    """Offer the print planner both maximal exact runs and legal isolated second-pass TABs."""
    if not project.get('harmony_v2'):
        return candidates
    from guitar_repeat_variants import VARIANT_POLICY, variant_pairs

    keys = _printed_keys(project, bars)
    music = performance_material(project, bars)
    result = []
    for c in candidates:
        a,b,size = c['first']-1,c['second']-1,c['length']
        if not (0 <= a < b and 0 < size <= b-a and b+size <= len(bars)):
            continue
        declared = variant_pairs(c)
        assessment = c['phrase_reuse_assessment']
        first_take = assessment.get('guitar_source') == 'first_performance'
        states = []
        for i in range(size):
            x,y = a+i,b+i
            left,right = music[x],music[y]
            strict_notes = (left.protected or right.protected or (not first_take and signatures is None) or
                            assessment.get('basis')=='performance_section' and not (left.vocal_picking and right.vocal_picking))
            match = (keys[x] == keys[y] and
                     (not strict_notes or left.notes == right.notes) and
                     (first_take or signatures is None or signatures[x] == signatures[y]))
            if match and (x+1,y+1) not in declared:
                states.append('shared')
            elif (keys[x][0] == keys[y][0] and keys[x][-1] == keys[y][-1]
                  and left.vocal_picking and right.vocal_picking and left.attacks == right.attacks
                  and not (left.rings_in or left.rings_out or right.rings_in or right.rings_out)):
                states.append('variant')
            else:
                states.append('separate')
        # A route jump must start and finish with no note ringing across it.
        def offer(lo, hi, variants):
            while lo < hi and (states[lo]!='shared' or music[a+lo].rings_in or music[b+lo].rings_in):
                lo += 1
            while hi > lo and (states[hi-1]!='shared' or music[a+hi-1].rings_out or music[b+hi-1].rings_out):
                hi -= 1
            length = hi-lo
            # Keep a complete phrase the existing reader already admitted at its original boundaries.
            # Every offset and both entry/exit sustains have passed the current sharing checks.
            if (length and lo==0 and hi==size and not variants and not declared and assessment.get('valid')
                    and assessment.get('basis')!='performance_section'):
                result.append(c)
                return
            if length <= 0:
                return
            complete_vocal = (
                assessment.get('basis') in ('complete_vocal_phrases', 'aligned_syllables_and_recorded_phrase')
                and len(assessment.get('paired_lyric_lines') or ()) >= 2
                and (bars[b+hi-1]['end_seconds'] - bars[b+lo]['start_seconds']) >= 12.0
            )
            floor = 6 if complete_vocal else 8
            if any(sum(not bar.get('pickup') for bar in bars[s+lo:s+hi]) < floor for s in (a,b)):
                return
            variants = [i for i in variants if lo < i < hi-1]
            if len(variants)>2 or any(y-x==1 for x,y in zip(variants,variants[1:])):
                return
            if variants:
                # Weight the alternate TAB by sounding time, including ringing strings.
                def weight(i):
                    return max(sum(max(0,min(z, keys[s+i][0][1])-max(0,t)) for t,z,*_ in music[s+i].notes)
                               for s in (a,b))
                total = sum(weight(i) for i in range(lo,hi))
                ratio = 1-sum(weight(i) for i in variants)/total if total else 0.
                if ratio+1e-9 < VARIANT_POLICY['minimum_shared_note_duration_ratio']:
                    return
            if lo==0 and hi==size and not variants and not declared:
                result.append(c)
                return
            first, second, last = a+lo+1, b+lo+1, b+hi
            gap = b-a-length
            method = c['method']
            if not gap:
                method = 'repeat'
            elif method == 'repeat' or (hi < size and gap <= length):
                method = 'volta' if last < len(bars) else 'ds'
            if method == 'ds' and last == len(bars):
                return
            ending = max(last+1, c.get('second_ending_last') or b+size) if method=='volta' else None
            if ending and ending > len(bars):
                return
            gain = c['reading_gain'] * length/size - len(variants)/4
            if gain <= 0:
                return
            evidence = {**assessment, 'continuous_return_seconds':bars[last-1]['end_seconds']-bars[second-1]['start_seconds'],
                        'variant_regions':len(variants), 'reading_gain':gain}
            out = dict(c,first=first,second=second,length=length,last=last,method=method,
                       second_ending_last=ending,reading_gain=gain,phrase_reuse_assessment=evidence)
            out.pop('variant_bars',None)
            if variants:
                out['variant_bars'] = [dict(canonical_measure=a+i+1,source_measure=b+i+1,**{'pass':2}) for i in variants]
                out.setdefault('melody_evidence',assessment.get('paired_lyric_lines',assessment.get('phrase_evidence')))
            result.append(out)

        # Try each exact run, and bridge at most two single variant bars between exact runs.
        runs = []
        i = 0
        while i < size:
            if states[i] != 'shared':
                i += 1
                continue
            start = i
            while i < size and states[i] == 'shared':
                i += 1
            runs.append((start,i))
        for j,(lo,hi) in enumerate(runs):
            offer(lo,hi,[])
            variants = []
            for near,end in runs[j+1:j+3]:
                if near != hi+1 or states[hi]!='variant':
                    break
                variants.append(hi)
                hi=end
                offer(lo,hi,variants)
    return result


def performance_candidates(groups, bars):
    """Former editions nominate bar positions only. Reconcile the current music before sharing."""
    from itertools import combinations
    from similar_accompaniment import FIRST_PASS_POLICY
    for group in groups:
        length = group['length']
        for a,b in combinations(sorted(set(group['starts'])),2):
            if a < 0 or b+length > len(bars) or b-a < length or length < 8:
                continue
            last = b+length
            gap = b-a-length
            method = 'repeat' if not gap else 'volta' if gap<=length and last<len(bars) else 'ds'
            if method=='ds' and last==len(bars):
                continue
            gain = length/4-.5
            yield dict(first=a+1,second=b+1,length=length,last=last,method=method,reading_gain=gain,
                       second_ending_last=last+1 if method=='volta' else None,
                       phrase_reuse_assessment=dict(version=3,valid=True,policy=FIRST_PASS_POLICY,basis='performance_section',
                         guitar_source='first_performance',reading_gain=gain,variant_regions=0,
                         continuous_return_seconds=bars[last-1]['end_seconds']-bars[b]['start_seconds']))


def frozen_plan(project,old,excluded=(),performance_groups=()):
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
    reconcile = bool(project.get('harmony_v2'))
    existing=[]
    if saved_groups:
        for group in saved_groups:
            assessment=group.get('phrase_reuse_assessment')
            if not assessment or not assessment.get('valid'):
                continue
            ending=group.get('second_ending')
            existing.append(dict(first=group['canonical_first'],second=group['second_first'],
                last=group['second_last'],length=group['length_bars'],method=group['method'],
                second_ending_last=ending[-1] if ending else None,reading_gain=assessment.get('reading_gain',1.),
                phrase_reuse_assessment=assessment,**{k:group[k] for k in ('variant_bars','melody_evidence') if k in group},excerpt_only=group.get('refrain_reprise',False)))
    if not saved_groups or reconcile:
        choices=frozen_candidates(project,bars,signatures)+instrumental_candidates(project,bars,signatures)
        existing=existing + choices if reconcile else select_candidates(existing + choices,len(bars))
    from sung_phrase_returns import whole_phrase_candidates
    whole = whole_phrase_candidates(project, bars)
    choices = existing + whole + similar_candidates(project, bars, signatures)
    if reconcile:
        choices.extend(performance_candidates(performance_groups,bars))
        choices = reconcile_harmony_candidates(project,bars,choices,signatures)
    choices=[c for c in choices if (c["first"],c["second"],c["length"]) not in excluded]
    if not reconcile and saved_groups and select_candidates(choices,len(bars)) == existing:
        return old
    if not reconcile and not choices:return old
    music_digest = fingerprint(signatures) if reconcile else old.get('source_music_sha256') or fingerprint(signatures)
    plan=build_plan(shared,vocal,project['arrangements']['guitar'],lambda s,v,g,n:signatures[n-1],
                    lambda value:music_digest,block_label,
                    lambda *_:choices,actual_timeline=bars)
    if not reconcile and not plan['repeat_groups']:return old
    result={**old,**plan,'actual_measure_timeline':bars,'actual_measure_signatures':signatures,'variant_printed_bars':0,
            'source_music_sha256':music_digest, 'shared_span_bars':plan['saved_bars'],
            'no_fold_reason':None if plan['repeat_groups'] else '没有适合共用的完整乐段','frozen_reading_revision':1}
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
