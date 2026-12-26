"""全曲起音资格、主导乐器和两种目标乐器共用的核心音符覆盖率。"""
from bisect import bisect_left
from collections import Counter, defaultdict
from copy import deepcopy
from math import ceil

from accompaniment_analysis import SongClock
from accompaniment_observations_v38 import US, check, project, sealed, validate, measure_vocal
from accompaniment_policy import ordered_total, shared_plan_version_for, verified_motif
from harmony_v2_guitar import _digest
from instrumental_source_melody import fingerprint
from polyphonic_ir_v3 import NON_PITCHED_FAMILIES
import vocal_cleanup_v38 as cleanup

KEY = 'accompaniment_v38'
WEIGHTS = dict(foreground=3,pattern=2,skeleton=1)
TARGETS = ('guitar','piano')


def _attacks(events, peaks):
    times = [r['time_us'] for r in peaks]
    for r in events:
        if r['family'] in NON_PITCHED_FAMILIES or r['end_us']-r['start_us']<45000:
            continue
        i = bisect_left(times,r['start_us']-55000)
        nearby = [p for p in peaks[i:i+3] if abs(p['time_us']-r['start_us'])<=55000
                  and p['drum_ratio']<2 and p['prominence']>=.7]
        # 已共振的弦再次被拨响时，整段能量未必明显上升。视图与通量
        # 只能替代起音增幅，仍须有窄带谐波，避免鼓声或宽带环境音开门。
        multi = len(set(r['views']))>=2
        corroborated = multi or bool(nearby)
        contrast = 2. if multi and nearby else 2.6 if corroborated else 3.1
        if (r['contrast_db']>=contrast
                and r['band_db']>=r['level_db']-(24 if corroborated else 21)
                and r['band_db']>-93 and (corroborated or r['rise_db']>=8)):
            yield dict(r,verified=multi or r['rise_db']>=8,flux=bool(nearby))


def _timeline(clock, events, peaks=(), quiet_us=(), *, precise=False, grid=120):
    # 先用每次实测起音圈定连续演奏范围，再处理无后续起音的余响。
    slots = defaultdict(list)
    for r in events:
        raw = clock.tick(r['start_us']/US) if precise and 'start_us' in r else r['start_tick']
        slots[max(0,round(raw/grid)*grid)].append(r)
    # 在两个已证实的多音簇之间，逐声通量可证实漏标的重击；不向乐句外外推。
    strong = sorted(t for t,rows in slots.items() if len({n['pitch'] for n in rows if 'pitch' in n})>=2)
    for peak in peaks:
        t = round(clock.tick(peak['time_us']/US)/120)*120
        i = bisect_left(strong,t)
        if (0<i<len(strong) and strong[i]-strong[i-1]<=960 and peak['strength']>=6
                and peak['drum_ratio']<.6 and peak['reexcitation']>=.9):
            slots[t].append(dict(end_tick=t+120))
    quiet = [(clock.tick(a/US),clock.tick(z/US)) for a,z in quiet_us]
    starts = sorted(slots)
    windows = []
    end = active = -1
    for t in range(0,clock.total_ticks,grid):
        local = slots[t]
        if local:
            end = max(end,max(r['end_tick'] for r in local))
            i = bisect_left(starts,t)+1
            following = starts[i] if i<len(starts) else None
            active = t+120
            if following is not None:
                gap = following-t
                # 三拍以内夹在两次实测起音间的乐器活动保持连续。真实静音优先。
                if gap<=1440 and not any(min(z,following)-max(a,t)>=120 for a,z in quiet):
                    active = following
        state = 'active' if t<active else 'ringout' if t<end+240 and end>=0 else 'ambient_rest'
        if any(a<=t<z-1e-6 for a,z in quiet) and not local:
            state = 'ambient_rest'
        if windows and windows[-1]['state']==state:
            windows[-1]['end_tick'] = min(t+grid,clock.total_ticks)
        else:
            windows.append(dict(start_tick=t,end_tick=min(t+grid,clock.total_ticks),state=state))
    for r in windows[1:-1]:
        if r['state']=='ambient_rest' and r['end_tick']-r['start_tick']<240:
            r['state']='ringout'
    return windows


def allowed(timeline,t,lead=False):
    return any(r['start_tick']<=t<r['end_tick'] and
               (r['state']=='active' or lead and r['state']=='lead_only') for r in timeline)


def core(rows, *, precise=False):
    """同音同攻击在不同视图只计一次。输出分子、分母及每个事件的用途。"""
    if precise:
        from accompaniment_plan_v39 import acoustic_groups
        groups = sorted(acoustic_groups(rows),key=lambda g:(g[0]['start_us'],g[0]['pitch'],g[0]['id']))
    else:
        by_slot = defaultdict(list)
        for r in rows:
            by_slot[round(r['start_tick']/60),r['pitch']].append(r)
        groups = [by_slot[k] for k in sorted(by_slot)]
    items = []
    for candidates in groups:
        if precise:
            r = max(candidates, key=lambda e:(len(e['views']), e['rise_db'], e['contrast_db'], -e['id']))
        else:
            r = max(candidates,key=lambda e:(len(e['views']),e['rise_db']))
        p = r['pitch']
        role = ('skeleton' if p<48 or r['family']=='bass' else
                'foreground' if p>=60 and r['end_tick']-r['start_tick']>=240 else 'pattern')
        items.append(dict(ref=r['id'],family=r['family'],role=role,weight=WEIGHTS[role]))
    den = sum(i['weight'] for i in items)
    counts = Counter()
    for i in items:
        counts[i['family']] += i['weight']
    leader = counts.most_common(1)[0][0] if den else None
    routes = {}
    for instrument in TARGETS:
        num = counts[instrument]
        coverage = round(num/den,6) if den else None
        foreign = [i['ref'] for i in items if i['role']=='foreground' and i['family']!=instrument]
        if not den:
            mode = 'template_fallback'
        elif coverage>=.55:
            mode = 'original_plus_lead' if foreign else 'original_mirror'
        elif counts[leader]/den>=.65:
            mode = 'cross_adapt'
        else:
            mode = 'synthesis'
        routes[instrument] = dict(mode=mode,coverage=coverage,covered_weight=num,core_weight=den,
                                  independent_lead=foreign)
    return dict(leader=leader,core=items,routes=routes)


def repeated_support(rows,attacks,bars):
    """用两个以上公共音定位同型小节，局部弱候选仍须同格、同音且有窄带上升。"""
    starts = [b['start_tick'] for b in bars]
    def locate(r):
        t = round(r['start_tick']/120)*120
        i = bisect_left(starts,t+1)-1
        if i>=0 and t<bars[i]['end_tick']:
            return i,(t-starts[i],r['pitch'])
    patterns = defaultdict(set)
    verified = {r['id'] for r in attacks}
    for r in attacks:
        if r['family']=='guitar' and (found:=locate(r)):
            i,key = found
            patterns[i].add(key)
    for r in rows:
        if (r['family']!='guitar' or r['id'] in verified or r['rise_db']<2 or r['contrast_db']<3
                or r['band_db']<=-85 or r['band_db']<r['level_db']-20 or not (found:=locate(r))):
            continue
        i,key = found
        here = patterns.get(i,set())
        if any(j!=i and key in pat and len(pat & here)>=2 and bars[i].get('meter')==bars[j].get('meter')
               for j,pat in patterns.items()):
            yield r


def _rhythmic_support(shared,clock,events,peaks):
    """已经有真实和弦簇的小节，允许同小节内时频起音与逐声峰共同补证。"""
    by_bar = sorted(n['start_tick'] for n in events if n['family']=='guitar')
    flux = [p['time_us'] for p in peaks if p['prominence']>=1.5 and p['drum_ratio']<1]
    for bar in shared.get('measure_textures',()):
        if bar.get('kind') not in ('block','strum') or bar.get('terminal_no_new_reattack'):
            continue
        i,j = (bisect_left(by_bar,bar[k]) for k in ('start_tick','end_tick'))
        if j-i<2 or not any(b-a<=48 for a,b in zip(by_bar[i:j-1],by_bar[i+1:j])):
            continue
        for k,hit in enumerate(bar.get('attacks',())):
            if hit.get('source') not in ('other','accompaniment') or hit.get('seconds') is None:
                continue
            us = round(hit['seconds']*US)
            if bisect_left(flux,us-48000)==bisect_left(flux,us+48001):
                continue
            if len({r['pitch_midi'] for r in hit.get('pitches',()) if r.get('weight',0)>0
                    and r.get('sustain_weight',0)>0})>=2:
                t = round(clock.tick(us/US))
                yield dict(start_tick=t,end_tick=t+120,ref=[bar['measure'],k],start_us=us)


def _cadence_heads(shared,clock,attacks,peaks):
    """保留持续扫弦收束时的最后一次重击。后续单调衰减只提供收音时间。"""
    from strum_transcription_solver import _cadence_energy
    times = [p['time_us'] for p in peaks]
    guitar = sorted(r['start_tick'] for r in attacks if r['family']=='guitar')
    for bar in clock.project['timing']['measure_timeline']:
        a,z = bar['start_tick'],bar['end_tick']
        if (not any(s['kind']=='vocal' and s['start_tick']<=a<s['end_tick']
                    for s in shared.get('sections',()))
                or bisect_left(guitar,a)-bisect_left(guitar,a-960)<2):
            continue
        energy = _cadence_energy(bar,shared)
        if not energy:
            continue
        ref,us = energy
        for i in range(bisect_left(times,us-65000),bisect_left(times,us+65001)):
            peak = peaks[i]
            if (peak['drum_ratio']<.35 and peak['prominence']>=1 and peak['reexcitation']>=1
                    and round(clock.tick(peak['time_us']/US)/120)*120==a):
                yield dict(start_tick=a,end_tick=z,ref=ref,peak=i,start_us=us)
                break


def _tail_attacks(shared,clock,events):
    """尾奏只使用有音高、局部起音和后续谐波支撑的时频观测。开场不使用这条通路。"""
    tails = [s for s in shared.get('sections',()) if s['kind']=='outro']
    for bar in shared.get('measure_textures',()):
        if not tails or bar.get('terminal_no_new_reattack'):
            continue
        for i,hit in enumerate(bar.get('attacks',())):
            if hit.get('source',bar.get('source')) not in ('other','accompaniment',None):
                continue
            tick = round(clock.tick(hit['seconds'])) if 'seconds' in hit else hit.get('tick')
            if tick is None or not any(s['start_tick']<=tick<s['end_tick'] for s in tails):
                continue
            if hit.get('strength',0)<=0 or any(abs(n['start_tick']-tick)<60 for n in events):
                continue
            pitched = [n for n in hit.get('pitches',()) if n.get('pitch_midi') is not None
                       and n.get('weight',0)>0 and n.get('relative_weight',1)>=.4
                       and n.get('sustain_weight',0)>=n['weight']]
            if not pitched:
                continue
            yield dict(start_tick=tick,end_tick=tick+120,
                       ref=[bar['measure'],i],pitches=sorted({n['pitch_midi'] for n in pitched}),
                       start_us=round(hit.get('seconds',clock.seconds(tick))*US),
                       strength=hit['strength'])


def effective_sections(sections, voice, clock, timeline, *, precise=False):
    """在原有分段副本中切出持续主唱。保留其余器乐段的编号，避免后续间奏整体改号。"""
    result = []
    for index,s in enumerate(sections,1):
        a,z = s['start_tick'],s['end_tick']
        groups = []
        if s['kind']=='interlude':
            for n in voice:
                if n['kind']!='wordless_vocal' or n['end_tick']<=a or n['start_tick']>=z:
                    continue
                t = n['start_tick']
                prev = groups[-1][-1]['end_tick'] if groups else None
                if (prev is None or t-prev>960 or clock.seconds(t)-clock.seconds(prev)>1.15 or
                        any(w['state']=='ambient_rest' and min(w['end_tick'],t)-max(w['start_tick'],prev)>=720
                            for w in timeline)):
                    groups.append([])
                groups[-1].append(n)
        windows = []
        for group in groups:
            x,y = max(a,group[0]['start_tick']),min(z,group[-1]['end_tick'])
            anchors = [n for n in group if n.get('strong')]
            if not anchors or y-x<720:
                continue
            duration = sum(min(y,n['end_tick'])-max(x,n['start_tick']) for n in anchors)
            bars = clock.project['timing']['measure_timeline']
            total = ordered_total if precise else sum
            length = total(max(0,min(y,b['end_tick'])-max(x,b['start_tick']))/
                           (b['end_tick']-b['start_tick']) for b in bars)
            # 短填句只有在高能量持续至少一拍半时才接管伴奏。气口仍属于原乐句。
            high = sum(min(y,n['end_tick'])-max(x,n['start_tick']) for n in anchors
                       if n['relative_db']>=-9)
            if duration>=.5*(y-x) and (length>=2 or high>=720):
                # 长主唱收音后延续本小节的伴奏，真实停顿仍由门控逐音拦截。
                if length>=2:
                    y = min(z,next((b['end_tick'] for b in bars if b['start_tick']<y<=b['end_tick']),y))
                x,y = a if x-a<=480 else x,z if z-y<=240 else y
                if windows and x<=windows[-1][1]:
                    windows[-1] = (windows[-1][0],max(y,windows[-1][1]))
                else:
                    windows.append((x,y))
        sid = s.get('id',f'instrumental_section_{index:03}')
        if not windows:
            result.append(dict(s,id=sid) if s['kind']!='vocal' else dict(s))
            continue
        def part(left,right,role,ident):
            if right<=left:
                return
            row = dict(s,kind=role,id=ident,start_tick=left,end_tick=right,
                       start_seconds=s.get('start_seconds',clock.seconds(left)) if left==a else clock.seconds(left),
                       end_seconds=s.get('end_seconds',clock.seconds(right)) if right==z else clock.seconds(right),
                       parent_section_id=sid)
            if role=='vocal':
                row.update(label='无词演唱',wordless_vocal=True)
            result.append(row)
        cursor = a
        for j,(x,y) in enumerate(windows,1):
            part(cursor,x,s['kind'],sid if j==1 else f'{sid}_part{j}')
            part(x,y,'vocal',f'{sid}_voice{j}')
            cursor = y
        part(cursor,z,s['kind'],sid if windows[0][0]==a and len(windows)==1 else f'{sid}_part{len(windows)+1}')
    return result


def build(vocal, shared, record, full, *, precise=False, recover_harmonic=True):
    clock = SongClock(vocal)
    all_rows = list(project(record,clock))
    attacks = list(_attacks(all_rows,full['peaks']))
    repeats = list(repeated_support(all_rows,attacks,vocal['timing']['measure_timeline']))
    tail = list(_tail_attacks(shared,clock,attacks))
    rhythm = list(_rhythmic_support(shared,clock,attacks,full['peaks']))
    cadence = list(_cadence_heads(shared,clock,attacks,full['peaks']))
    windows = _timeline(clock,attacks+repeats+tail+rhythm+cadence,full['peaks'],record.get('quiet_us',()))
    section_windows = windows
    start = clock.total_ticks
    decay = shared.get('terminal_decay_constraint',{}).get('observation')
    if decay and decay.get('status')=='supported':
        start = max(0,ceil(clock.tick(decay['start_seconds'])-1e-6))
    extra = {}
    if precise:
        import accompaniment_plan_v39 as precision
        bars = vocal['timing']['measure_timeline']
        terminal_us = round((decay['start_seconds'] if decay and decay.get('status')=='supported'
                             else clock.seconds(clock.total_ticks))*US)
        resolved, superseded = precision.resolve(record, clock, full['peaks'], bars, terminal_us)
        extra.update(resolved_events=resolved, superseded_events=superseded, terminal_start_us=terminal_us)
        rows = [r for r in precision.event_rows(dict(observations=record, plan=dict(version=3, **extra)), clock)
                if precision.within_recording(r['start_us'], record.get('quiet_us', ()), terminal_us)]
        attacks = list(precision._attacks(rows, full['peaks']))
        repeats = list(precision.repeated_support(rows, attacks, bars))
        repeat_ids = {(r['id'],r['family']) for r in repeats}
        attacks = list(precision._attacks(rows, full['peaks'], repeat_ids))
        tail = list(_tail_attacks(shared,clock,attacks))
        rhythm = list(_rhythmic_support(shared,clock,attacks,full['peaks']))
        cadence = list(_cadence_heads(shared,clock,attacks,full['peaks']))
        windows = _timeline(clock,attacks+repeats+tail+rhythm+cadence,full['peaks'],record.get('quiet_us',()),precise=True)
        windows = precision.limit_at_start(windows, attacks+repeats, clock)
        if recover_harmonic:
            activity = precision.harmonic_activity(windows,shared,clock,attacks+repeats,full['peaks'],
                                                   record.get('quiet_us',()),start)
            if activity:
                windows = precision.apply_harmonic_activity(windows,activity)
                extra['harmonic_activity'] = activity
    if decay and decay.get('status')=='supported':
        if start<clock.total_ticks:
            windows = [dict(r,end_tick=min(start,r['end_tick'])) for r in windows if r['start_tick']<start]
            windows.append(dict(start_tick=start,end_tick=clock.total_ticks,state='ringout'))
            if precise:
                section_windows = [dict(r,end_tick=min(start,r['end_tick'])) for r in section_windows
                                   if r['start_tick']<start] + [windows[-1]]
    voice, breaths = _voice_and_breaths(vocal,clock)
    effective = effective_sections(shared.get('sections',[]),voice,clock,section_windows if precise else windows,
                                   precise=precise)
    times = [n['start_tick'] for n in attacks]
    def segment(b,a,z):
        group = attacks[bisect_left(times,a):bisect_left(times,z)]
        activity = sorted({n['kind'] for n in voice if n['start_tick']<z and a<n['end_tick']})
        # 以簇首为准，避免同一次扫弦刚好跨过两个取整格而被拆成单音。
        clusters = []
        for r in group:
            if r['family']!='guitar':
                continue
            if not clusters or r['start_us']-clusters[-1][0]>48000:
                clusters.append((r['start_us'],set()))
            clusters[-1][1].add(r['pitch'])
        sizes = [len(pitches) for _,pitches in clusters]
        style = ('strum' if sizes and sum(x>=2 for x in sizes)/len(sizes)>=.55
                 else 'picking' if sizes else 'other')
        return dict(start_tick=a,end_tick=z,vocal=activity,style=style,**core(group,precise=precise))
    bars, halves, phrases = _segments(vocal['timing']['measure_timeline'],segment)
    return sealed(version=3 if precise else 2,weights=WEIGHTS,clock_digest=_digest(vocal['timing']),
                  effective_sections=effective,tail_attacks=tail,rhythm_attacks=rhythm,
                  cadence_heads=cadence,terminal_start_tick=start,
                  voice=voice,breaths=breaths,structure=shared.get('sections',[]),gate=windows,
                  repeated_support=[r['id'] for r in repeats],
                  attacks=[r['id'] for r in attacks],bars=bars,halves=halves,phrases=phrases,**extra)


def _voice_and_breaths(vocal,clock):
    decisions = {r['id']:r for r in vocal[cleanup.KEY]['record']['decisions']}
    voice = [dict(start_tick=n['start_tick'],end_tick=n['end_tick'],
                  **{k:decisions[n['id']][k] for k in ('id','kind','strong','relative_db','independence_db')})
             for n in vocal['quantized_notes']]
    breaths = []
    for prev,nxt in zip(voice,voice[1:]):
        a,z = prev['end_tick'],nxt['start_tick']
        if 0<z-a and clock.seconds(z)-clock.seconds(a)<=.6:
            breaths.append(dict(kind='short_breath',start_tick=a,end_tick=z))
    return voice, breaths


def _segments(timeline,segment):
    bars, halves, phrases = [],[],[]
    for b in timeline:
        a,z = b['start_tick'],b['end_tick']
        half = (a+z)//2
        bars.append(dict(measure=b['number'],**segment(b,a,z)))
        for x,y in ((a,half),(half,z)):
            if x==y:
                continue
            h = segment(b,x,y)
            halves.append(h)
            key = (h['leader'],h['style'],bool(h['routes']['guitar']['independent_lead']))
            if not phrases or key!=last:
                phrases.append(dict(start_tick=x,end_tick=y,id=len(phrases)))
            else:
                phrases[-1]['end_tick'] = y
            h['phrase_id'] = phrases[-1]['id']
            last = key
    for p in phrases:
        p.update(segment(None,p['start_tick'],p['end_tick']))
    return bars, halves, phrases


def _attach_legato(line,neighbors,candidates,sung,gate):
    """弱起音只能给已独立确认的长音续接一步，不参与原锚点的资格统计。"""
    for before in (True,False):
        anchor = line[0 if before else -1]
        if (anchor['end_tick']-anchor['start_tick']<960 or anchor['separation']<14
                or not anchor['independent_attack'] and anchor['end_tick']-anchor['start_tick']<1440):
            continue
        options = []
        for n in neighbors:
            if n['family']!=anchor['family'] or not 0<abs(n['pitch_midi']-anchor['pitch_midi'])<=5:
                continue
            a,z = n['start_tick'],n['end_tick']
            x,y = (z,anchor['start_tick']) if before else (anchor['end_tick'],a)
            if not 0<=y-x<=120:
                continue
            if any(r['start_tick']<z and a<r['end_tick'] for r in candidates):
                continue
            if any(l<y and x<r for l,r in sung) or any(w['state']!='active' and
                    w['start_tick']<max(z,y) and min(a,x)<w['end_tick'] for w in gate['timeline_v38']):
                continue
            options.append(n)
        if len(options)==1:
            note = options[0]
            line.insert(0 if before else len(line),note)
            neighbors.remove(note)


def foreground_phrases(events,ir,voice,gate,clock,*,accepted=(),evidence=None):
    """在无主唱间奏中从独立包络、持续时间和相邻音方向追踪高声部。"""
    from statistics import median
    if evidence is not None:
        from accompaniment_plan_v312 import MELODIC_STEP
    pitched = [dict(n,ref='observation/'+str(n['id'])) for n in events
               if n['family'] not in NON_PITCHED_FAMILIES]
    precise = 'terminal_start_us' in gate
    if precise:
        from accompaniment_plan_v39 import background_duplicate, onset_slot
    measured = {n['pitch']:[] for n in pitched} if precise else {}
    if precise:
        for n in pitched:
            measured[n['pitch']].append(n)
    for key in ('inner_voices','lead_voice'):
        for n in ir.get(key,()):
            if n.get('is_drum') or n.get('percussive_artifact') or n.get('family') in NON_PITCHED_FAMILIES:
                continue
            row = dict(ref=key+'/'+str(n['event_id']),family=n.get('family','other'),
                pitch=n['pitch_midi'],start_us=round(n['start_seconds']*US),end_us=round(n['end_seconds']*US),
                start_tick=round(clock.tick(n['start_seconds'])),end_tick=round(clock.tick(n['end_seconds'])),
                views=n.get('views',()),rise=n.get('rise_dom',0.),energy=n.get('rel_e',0.),
                verified=n.get('verified_attack',False),harmonicity=n.get('harmonicity',0.))
            if evidence is not None:
                row = evidence.ir_row(row, n)
            if (not precise or verified_motif(n) or n.get('rescue_verified')
                    or not background_duplicate(row, measured.get(row['pitch'], ()),accepted)):
                pitched.append(row)
    sung = [(n['start_tick'],n['end_tick']) for n in voice if n['kind'] in ('wordless_vocal','lyric_vocal')]
    phrases = []
    for s in ir.get('sections',()):
        if s['kind']!='interlude':
            continue
        sid = s['section_id']
        a,z = s['start_tick'],s['end_tick']
        local = [n for n in pitched if a<=n['start_tick']<z]
        candidates = {}
        neighbors = []
        for n in local:
            p = n['pitch']
            t = round(n['start_tick']/120)*120
            if precise:
                t = onset_slot(gate, clock, n['start_us'], t, lead=True, bounds=(a,z))
            end = min(z,round(n['end_tick']/120)*120)
            if evidence is not None and (n['end_tick'] - n['start_tick'] < 240 or t is not None and end-t < 240):
                evidence.reject_short_pad(n)
            if p<67 or p>100 or t is None or t<a or end-t<240 or not allowed(gate['timeline_v38'],t,True):
                continue
            if not any(r.get('section_id',sid)==sid and r['start_tick']<=t<r['end_tick']
                       and not r.get('motif_id') for r in gate['allowed_onset_intervals']):
                continue
            if any(x<=t<y for x,y in sung):
                continue
            blockers = [x for x,y in sung if t<x<end]
            blockers.extend(r['start_tick'] for r in gate['rest_intervals'] if t<r['start_tick']<end)
            end = t+(min([end,*blockers])-t)//120*120
            if end-t<240:
                if evidence is not None:
                    evidence.reject_short_pad(n)
                continue
            proof = evidence.candidate(n) if evidence is not None else None
            if evidence is not None and proof is None:
                continue
            low = [r for r in local if r['pitch']<=p-5 and r['start_tick']<end and r['end_tick']>t-60]
            base = {round(r['start_tick']/120) for r in low}
            if len(base)<2:
                continue
            register = p-median([r['pitch'] for r in low])
            if register<9:
                continue
            onset = n.get('rise_db',0.)>=3 or n.get('rise',0.)>=.5 or n.get('verified')
            sustain = (n.get('sustain_db',-120)>-85 and n.get('contrast_db',0)>=2
                       or n.get('harmonicity',0)>=.04 and n.get('energy',0)>=.04)
            if evidence is not None:
                onset = proof['verified_attack']
            elif not (sustain or onset and len(n['views'])>=2):
                continue
            # 同格倍频若随基音一同消退，就没有独立的旋律持续贡献。
            harmonics = [r for r in low if abs(r['start_us']-n['start_us'])<=65000
                         and p-r['pitch'] in (12,19,24,28,31,34,36)]
            if harmonics and evidence is None:
                fundamentals = {r['pitch'] for r in harmonics}
                release = max(r['end_tick'] for r in harmonics)
                # 重复击弦可连续激励同一泛音。检查整个高音期间仍在共振的低音。
                coupled = [r for r in low if p-r['pitch'] in (12,19,24) and r['pitch'] in fundamentals]
                # 基音中断而高音仍跨拍持续，是单独的包络依据。
                coverage = [u for u in range(t,end,120)
                            if any(r['start_tick']<=u+50 and r['end_tick']>u+50 for r in coupled)]
                if len(coverage)*120>=(end-t)*.8:
                    release = max(release,max(r['end_tick'] for r in coupled))
                if not (sustain and end-release>=360 and
                        (onset or end-release>=960 and len(base)>=5)):
                    continue
            if evidence is None and n['family']=='piano' and len({round(r['start_tick']/120) for r in low
                                            if r['family'] not in ('piano','bass')})<3:
                continue
            if evidence is None and n['family'] in ('guitar','piano') and (end-t<720 or not onset or register<14):
                continue
            if n['family']=='guitar' and not any(r['family']!='guitar' for r in low) and register<17:
                continue
            score = (end-t)/480 * min(2.,register/12) * (1.35 if n['family'] in ('wind_brass','synth_lead') else 1.)
            row = dict(start_tick=t,end_tick=end,pitch_midi=p,family=n['family'],source_ref=n['ref'],
                       source_start_us=n['start_us'],source_end_us=n['end_us'],backing_attacks=len(base),
                       separation=register,weight=round(score,5),independent_attack=bool(onset))
            if evidence is not None:
                row.update(proof)
                if not onset:
                    neighbors.append(dict(row,legato=True))
                    continue
            elif not onset and (end-t<960 or len(base)<4):
                # 连奏弱触键须有两个不同视图、高对比度和持续能量。任何相邻
                # 低音能解释为整数倍频时宁可不接，不用弱候选截短先前的长音。
                if (n['family'] in ('organ','synth_pad','synth_lead','wind_brass') and end-t<960
                        and sustain and n.get('contrast_db',0)>=5 and len(set(n['views']))>=2
                        and register>=14 and not any(p-r['pitch'] in (12,19,24,28,31,34,36)
                                                      for r in low)):
                    neighbors.append(dict(row,legato=True))
                continue
            if evidence is None and n['family'] in ('organ','strings_ensemble','synth_pad') and end-t<960:
                continue
            if t not in candidates or score>candidates[t]['weight']:
                candidates[t] = row
        lines = []
        for t,n in sorted(candidates.items()):
            if lines:
                prior = lines[-1][-1]
                gap = t-prior['end_tick']
                step = abs(n['pitch_midi']-prior['pitch_midi'])
                if gap<0:
                    if n['family']=='guitar' and prior['family']!='guitar':
                        continue
                    if step==0:
                        if n['end_tick']<=prior['end_tick'] or not n['independent_attack']:
                            continue
                    if (t-prior['start_tick']<240 or step>7 or
                            n['end_tick']<prior['end_tick'] and n['weight']<prior['weight']*.6):
                        continue
                    prior['end_tick'] = t
                if (gap<=480 and step<=7 and not any(x<t and prior['end_tick']<y for x,y in sung)
                        and not any(w['state']=='ambient_rest' and w['start_tick']<t
                                    and prior['end_tick']<w['end_tick'] for w in gate['timeline_v38'])):
                    lines[-1].append(n)
                    continue
            lines.append([n])
        for line in lines:
            if evidence is not None:
                evidence.attach(line,neighbors,candidates.values(),sung,gate)
            duration = sum(r['end_tick']-r['start_tick'] for r in line)
            if duration<960 or max(r['backing_attacks'] for r in line)<3:
                continue
            if evidence is not None and len(line)==1 and not evidence.single(line[0]):
                continue
            if evidence is None and len(line)==1 and (line[0]['family'] in ('guitar','piano','organ') and
                                  (duration<1440 or line[0]['separation']<16)):
                continue
            step_limit = MELODIC_STEP if evidence is not None else 5
            motion = sum(0<abs(x['pitch_midi']-y['pitch_midi'])<=step_limit for x,y in zip(line,line[1:]))
            if evidence is not None and len(line) > 1 and not motion:
                continue
            if len(line)>1 and not motion and (len({n['pitch_midi'] for n in line})==1
                    or max(n['end_tick']-n['start_tick'] for n in line)<960):
                continue
            if neighbors and evidence is None:
                _attach_legato(line,neighbors,candidates.values(),sung,gate)
                duration = sum(r['end_tick']-r['start_tick'] for r in line)
                motion = sum(0<abs(x['pitch_midi']-y['pitch_midi'])<=5 for x,y in zip(line,line[1:]))
            ident = 'foreground_'+sid+'_'+str(line[0]['start_tick'])
            for i,n in enumerate(line):
                n['id'] = ident+'_'+str(i)
            total = ordered_total if precise else sum
            weight = total((n['end_tick']-n['start_tick'])/480*n['separation']/12 for n in line)
            phrases.append(dict(id=ident,section_id=sid,start_tick=line[0]['start_tick'],
                                end_tick=line[-1]['end_tick'],duration_ticks=duration,
                                score=round(weight*(1+motion/len(line)),4),steps=motion,events=line))
    return phrases


def bind_foreground(snapshot,ir,gate,clock,bound=None):
    # 首轮按全曲观测规划演唱。器乐声部分解完成后，合并次级候选，再封存两种乐器共用的计划。
    base = snapshot['plan']
    plan = deepcopy(base)
    from accompaniment_plan_v39 import event_rows
    from accompaniment_policy import uses_precise_plan, uses_v312_plan
    precise = uses_precise_plan(snapshot.get('version'))
    accepted = set(plan['attacks']) if precise else set()
    if snapshot.get('version')==6:
        accepted.update(plan['repeated_support'])
    rows = event_rows(snapshot,clock)
    evidence = None
    if uses_v312_plan(snapshot.get('version')):
        from accompaniment_plan_v312 import ForegroundEvidence

        evidence = ForegroundEvidence(rows, snapshot.get('acoustic_v311', {}), accepted)
    phrases = foreground_phrases(rows,ir,plan['voice'],gate,clock,accepted=accepted,evidence=evidence)
    plan['foreground_phrases'] = phrases
    if evidence is not None:
        from accompaniment_plan_v312 import foreground_ir_sources

        plan['foreground_rejections'] = evidence.rejections(phrases)
        refs = {n['source_ref'] for p in phrases for n in p['events']}
        refs.update(n['source_ref'] for n in plan['foreground_rejections'])
        plan['foreground_ir_sources'] = foreground_ir_sources(ir, refs)
        gate['foreground_rejections'] = plan['foreground_rejections']
    for level in ('bars','halves','phrases'):
        for b in plan[level]:
            refs = [p['id'] for p in phrases if p['start_tick']<b['end_tick'] and b['start_tick']<p['end_tick']]
            if refs:
                b['foreground_ids'] = refs
                for target,route in b['routes'].items():
                    route.update(mode='original_plus_lead' if target==b['leader'] else 'synthesis',
                                 foreground_ids=refs)
    plan.pop('digest')
    updated = sealed(**{k:v for k,v in snapshot.items() if k not in ('plan','digest')},
                     base_plan_digest=base['digest'],plan=sealed(**plan))
    if bound and bound['plan']['clock_digest']==base['clock_digest'] and updated!=bound:
        raise ValueError(f"协议 {snapshot.get('version',5)} 前景乐句或共享路由重算不一致")
    gate.update(shared_plan_digest=updated['plan']['digest'],foreground_phrases=phrases)
    gate['digest'] = fingerprint({k:v for k,v in gate.items() if k!='digest'})
    return updated


def backing_limit(event,t):
    """短音和实际起音格只留低音。长音余下的网格可以恢复分解伴奏。"""
    if t<=event['start_tick'] or event['end_tick']-event['start_tick']<=480:
        return 54
    return event['pitch_midi']-5


def guitar_foreground(leads,dropped,phrases,protected,*, measured=False):
    """主奏先独立求弦位，长音下原有的分解留待高音弦确定后再分配。"""
    from instrumental_arrangement_v2 import _dropped_lead
    backing = []
    for phrase in phrases:
        replacement = []
        for n in phrase['events']:
            t = n['start_tick']
            if any(x<=t<y for x,y in protected):
                continue
            stop = min([n['end_tick']]+[x for x,y in protected if x>t])
            stop = t+(stop-t)//120*120
            if stop<=t:
                continue
            p = n['pitch_midi']
            proof = (dict(verified_attack=n['verified_attack'], onset_strength=n['onset_strength'],
                          relative_peak=n['relative_peak'], voice_weight=n['voice_weight'],
                          source_velocity=n['velocity'], velocity=n['velocity'],
                          foreground_source_ref=n['source_ref']) if measured else
                     dict(verified_attack=True, onset_strength=.98, relative_peak=1., voice_weight=1.))
            replacement.append(dict(id='inst2_'+n['id'],source_melody_id=n['id'],foreground_id=n['id'],
                source_request_pitch_midi=p,source_backbone_pitch_midi=p,source_attack_seconds=n['source_start_us']/US,
                source_end_seconds=n['source_end_us']/US,start_tick=t,end_tick=stop,
                section='interlude',section_id=phrase['section_id'],source='instrumental_melody_v2',
                role='instrumental_melody',instrumental_arrangement_v2=True,**proof))
        for melody in replacement:
            a,z = melody['start_tick'],melody['end_tick']
            kept = []
            for n in leads:
                t = n['start_tick']
                if a<=t<z:
                    if (z-a>480 and a<t and n.get('source_request_pitch_midi',128)
                            <=melody['source_request_pitch_midi']-5):
                        backing.append(n)
                    else:
                        dropped.append(_dropped_lead(n,'foreground_phrase',kept_source_id=phrase['id']))
                    continue
                if t<a<n['end_tick']:
                    n['end_tick']=a
                kept.append(n)
            leads[:] = kept+[melody]
    leads.sort(key=lambda n:n['start_tick'])
    return backing


def prepare(work, full, collected, bound, source_dir, reviewed=None, *, protocol=5, source_snapshot=None,
            source_gate=None, reproject_bars=False):
    from accompaniment_policy import uses_v311_plan, uses_v312_plan

    shared = work['shared_analysis']
    original = cleanup.predecessor(work['accepted_vocal_project'])
    saved = None
    if bound is None and source_snapshot is None:
        if not collected:
            raise ValueError('缺少清洗前的全曲四视图观测')
        obs = collected[0]
        measurements = measure_vocal(original,shared,obs,source_dir)
    else:
        saved = bound.get(KEY) if bound is not None else source_snapshot
        check(saved)
        obs = saved['observations']
        measurements = saved['cleanup']['measurements']
    validate(obs,shared,full)
    voice = cleanup.derive(original,measurements,obs['source_bindings'],obs['input_binding_digest'])
    # A strict replay validates the saved edition. Recompilation from observations
    # explicitly applies the current recovery rule.
    recover_harmonic = bound is None or 'harmonic_activity' in saved['plan']
    supplement = {}
    if uses_v311_plan(protocol):
        from accompaniment_observations_v311 import (recalibrate_acoustic_v311, reproject_acoustic_v311,
                                                     validate_acoustic_v311)
        from accompaniment_plan_v310 import require_observations
        if uses_v312_plan(protocol):
            from accompaniment_plan_v312 import build as build_plan
        else:
            from accompaniment_plan_v311 import build as build_plan
        from default_guitar_song_plan_v25 import protected_plucks
        from strum_transcription_evidence import capture_acoustic_v311

        require_observations(obs)
        guitar = work.get('arrangements', {}).get('guitar', {})
        capos = guitar.get('configuration', {}).get('capo_segments', ())
        manual, _ = protected_plucks(work) if 'notes' in guitar else ([], set())
        reuse_acoustic = saved is not None and uses_v311_plan(saved['version'])
        prior_gate = saved.get('protection_gate_v311') if reuse_acoustic else None
        supplied_gate = source_gate if source_gate is not None else prior_gate
        gate_fields = ('rest_intervals', 'ringout_intervals', 'guitar_exit_intervals',
                       'protected_intervals', 'confirmed_strum_intervals')
        context = dict(shared, capo_edges=[r['start_tick'] for r in capos],
                       harmony_v2=work.get('harmony_v2', shared.get('harmony_v2')),
                       protected_intervals=[*shared.get('protected_intervals', ()), *map(list, manual)],
                       confirmed_strum_intervals=[*shared.get('confirmed_strum_intervals', ()),
                                                   *guitar.get('pure_strum_sections', ())])
        if supplied_gate is not None:
            context['source_gate'] = supplement['protection_gate_v311'] = {
                k: deepcopy(supplied_gate[k]) for k in gate_fields if k in supplied_gate}
        if reuse_acoustic:
            validate_snapshot(saved, protocol=saved['version'])
            features = saved['acoustic_v311']
            if reproject_bars and features['clock_digest'] != _digest(voice['timing']):
                features = reproject_acoustic_v311(voice, context, obs, features, source_dir)
            elif bound is None:
                features = recalibrate_acoustic_v311(features)
        else:
            features = capture_acoustic_v311(voice, context, obs, source_dir)
        validate_acoustic_v311(features, obs, _digest(voice['timing']),
                               (b['number'] for b in voice['timing']['measure_timeline']))
        supplement['acoustic_v311'] = features
        plan = build_plan(voice, context, dict(obs, acoustic_v311=features), full, recover_harmonic=recover_harmonic)
    elif protocol==7:
        from accompaniment_plan_v310 import build as build_v310, require_observations
        require_observations(obs)
        capos = work['arrangements']['guitar'].get('configuration',{}).get('capo_segments', ())
        context = dict(shared,capo_edges=[r['start_tick'] for r in capos])
        plan = build_v310(voice,context,obs,full,recover_harmonic=recover_harmonic)
    else:
        plan = build(voice,shared,obs,full,precise=protocol==6,recover_harmonic=recover_harmonic)
    snapshot = sealed(version=protocol,observations=obs,cleanup=voice[cleanup.KEY]['record'],plan=plan,
                      listening_seed=reviewed,**supplement)
    if (bound is not None and plan['clock_digest']==saved['plan']['clock_digest']
            and (saved.get('base_plan_digest')!=plan['digest'] or saved['cleanup']!=snapshot['cleanup'])):
        raise ValueError(f'协议 {protocol} 清理或共享计划重算不符')
    work['accepted_vocal_project'] = voice
    work[KEY] = snapshot


def validate_snapshot(snapshot, vocal=None, *, protocol=5, ir=None):
    from accompaniment_policy import uses_precise_plan, uses_v310_plan, uses_v311_plan, uses_v312_plan

    check(snapshot)
    for k in ('cleanup','observations','plan'):
        check(snapshot[k])
    if (snapshot['plan'].get('version')!=shared_plan_version_for(protocol) or 'effective_sections' not in snapshot['plan']
            or 'foreground_phrases' not in snapshot['plan'] or not snapshot.get('base_plan_digest')):
        raise ValueError('需要重新生成含生效演奏区段的共享计划')
    if (snapshot['cleanup'].get('input_binding_digest')!=snapshot['observations']['input_binding_digest']
            or snapshot['cleanup']['source_bindings']!=snapshot['observations']['source_bindings']):
        raise ValueError('人声与全曲观测来自不同分轨或源工程')
    if snapshot['version']!=protocol:
        raise ValueError('共享演奏计划协议版本不符')
    if uses_precise_plan(protocol) and (snapshot['observations'].get('version')!='four-view-1'
                        or not all(k in snapshot['plan'] for k in
                                   ('resolved_events','superseded_events','terminal_start_us'))):
        raise ValueError(f'协议 {protocol} 缺少四视图候选解析或终止边界')
    if uses_v310_plan(protocol):
        from accompaniment_plan_v310 import BACKING_FIELDS, require_observations
        require_observations(snapshot['observations'])
        plan = snapshot['plan']
        if (not isinstance(plan.get('guitar_attacks'),list) or not isinstance(plan.get('repeated_support'),list)
                or any(type(b.get('picking_grid')) is not int or b['picking_grid'] not in (60,120)
                       for b in plan.get('bars', ()))
                or not plan.get('bars') or not all(isinstance(b.get('guitar_backing'),dict)
                    and all(k in b['guitar_backing'] for k in BACKING_FIELDS)
                    for b in plan['bars']+plan.get('halves', []))):
            raise ValueError(f'协议 {protocol} 缺少拨弦网格、吉他伴奏统计或独立起音')
        identities = {r['id'] for r in snapshot['observations']['events']}
        guitar, repeated = set(plan['guitar_attacks']), set(plan['repeated_support'])
        if guitar & repeated or not guitar | repeated <= identities:
            raise ValueError(f'协议 {protocol} 拨弦起音引用与原始观测不符')
    if uses_v311_plan(protocol):
        if uses_v312_plan(protocol):
            from accompaniment_plan_v312 import validate_plan

            validate_plan(snapshot['plan'], snapshot['observations'], snapshot.get('acoustic_v311'), vocal, ir=ir)
        else:
            from accompaniment_plan_v311 import validate_plan

            validate_plan(snapshot['plan'], snapshot['observations'], snapshot.get('acoustic_v311'), vocal)
    if vocal is not None:
        cleanup.predecessor(vocal,snapshot['observations']['source_bindings'])
        if (vocal.get(cleanup.KEY,{}).get('record')!=snapshot['cleanup']
                or _digest(vocal['timing'])!=snapshot['plan']['clock_digest']):
            raise ValueError(f'协议 {protocol} 人声或拍轴摘要不符')
        cleanup.verify_music(vocal)


def combine(raw, snapshot, clock, ir, *, harmony_windows=()):
    """全曲门控与原器乐门控取交集。主奏为空时单独复核有谐波攻击的拨弦。"""
    gate = deepcopy(raw)
    plan = snapshot['plan']
    intervals = plan['gate']
    sections = ir.get('sections',[])
    from accompaniment_plan_v39 import event_rows, microhole, onset_slot
    from accompaniment_policy import uses_precise_plan, uses_v310_plan, uses_v311_plan
    version = snapshot.get('version')
    precise = uses_precise_plan(version)
    candidates = list(event_rows(snapshot,clock))
    attacks = set(plan['attacks'])
    if version==6:
        attacks.update(plan['repeated_support'])
    measured = [r for r in candidates if r['id'] in attacks]
    first = next((n for n in candidates if n['id'] in attacks),None)
    def pickup_edge(t,z):
        # 包络窗可能晚于谐波首音。只校正全曲首音紧邻的短边沿，保留明确休止。
        return (first is not None and abs(first['start_tick']-t)<=2 and len(first['views'])>=2
                and first['rise_db']>=8 and first['contrast_db']>=5
                and clock.seconds(z)-clock.seconds(t)<=.04
                and any(r['start_tick']<=t<r['end_tick'] for r in raw.get('texture_activity_intervals',()))
                and any(r['start_tick']==z for r in raw.get('texture_onset_intervals',())))
    # 在有演奏依据的器乐段内，保留原分析器验证过的织体和它的真实微秒边沿。
    # 只有噪声的前奏既无音高锚点，也没有资格从整段能量反推第一声。
    anchors = [r['start_tick'] for r in candidates if r['id'] in attacks]
    anchors += [n['start_tick'] for n in plan.get('tail_attacks',())]
    anchors.sort()
    def supported_gap(t):
        i = bisect_left(anchors,t)
        return (0<i<len(anchors) and anchors[i]-anchors[i-1]<=1440
                and not any(a<=clock.seconds(t)*US<z for a,z in snapshot['observations'].get('quiet_us',())))
    terminal = plan.get('terminal_start_tick',clock.total_ticks)
    cuts = {0,clock.total_ticks}
    source_closures = [r for r in plan.get('recovery_protection', ())
                       if r['reason'] in ('ambient_rest', 'quiet', 'ringout')] if uses_v311_plan(version) else []
    keys = ('allowed_onset_intervals','texture_onset_intervals','rest_intervals',
            'ringout_intervals','lead_opened_intervals')
    for rows in [intervals,sections,source_closures,*(raw.get(k,[]) for k in keys)]:
        for r in rows:
            cuts.update((r['start_tick'],r['end_tick']))
    empty_recovery = []
    if precise and plan.get('harmonic_activity'):
        # The late analysis can mark an entire instrumental section as empty.
        # Assign a recovered beat by its start so an existing vocal beat can
        # still finish across a sub-beat section boundary.
        empty = [s for s in sections if s.get('section_status')=='analyzed_empty']
        for w in harmony_windows:
            t = w['start_tick']
            for s in empty:
                if not s['start_tick']<=t<s['end_tick']:
                    continue
                for r in plan['harmonic_activity']:
                    a,z = max(t,r['start_tick']),min(w['end_tick'],s['end_tick'],r['end_tick'])
                    if a<z:
                        empty_recovery.append((a,z))
                        cuts.update((a,z))
    quiet = []
    if precise:
        quiet = [(ceil(clock.tick(a/US)-1e-6),ceil(clock.tick(z/US)-1e-6))
                 for a,z in snapshot['observations'].get('quiet_us', ())]
        cuts.update(t for pair in quiet for t in pair)
        gate.update(terminal_start_us=plan['terminal_start_us'],
                    quiet_us=snapshot['observations'].get('quiet_us', []),
                    source_rest_intervals=deepcopy(raw.get('rest_intervals', [])))
    points = sorted(t for t in cuts if 0<=t<=clock.total_ticks)
    for key in keys:
        gate[key] = []
    timeline = []
    holes = {}
    restored_attacks = set()
    def hit(rows,t):
        return next((r for r in rows if r['start_tick']<=t<r['end_tick']),None)
    def add(rows,fields,t,z,source=None):
        # 网格向上取整可能晚几毫秒。源微秒边界必须与旧逐声求解器的输入一致。
        def edge(key,tick):
            if source and tick==source[key+'_tick'] and key+'_seconds' in source:
                return source[key+'_seconds']
            return clock.seconds(tick)
        if rows and rows[-1]['end_tick']==t and fields=={k:v for k,v in rows[-1].items()
                                                         if k not in ('start_tick','end_tick','start_seconds','end_seconds')}:
            rows[-1].update(end_tick=z,end_seconds=edge('end',z))
        else:
            rows.append(dict(**fields,start_tick=t,end_tick=z,start_seconds=edge('start',t),end_seconds=edge('end',z)))
    for t,z in zip(points,points[1:]):
        state = hit(intervals,t)['state']
        s = hit(sections,t)
        old = {k:hit(raw.get(k,[]),t) for k in keys}
        attrs = dict(section_id=s['section_id'],section=s['kind']) if s else dict(section_id=None,section='vocal')
        pickup = False
        restored = False
        if s:
            if (state!='active' and old['texture_onset_intervals'] and old['allowed_onset_intervals']
                    and t<terminal and supported_gap(t)
                    and any(x['start_tick']<z and t<x['end_tick']
                            for x in raw.get('texture_activity_intervals',()))):
                state = 'active'
            pickup = not precise and state=='active' and old['rest_intervals'] and pickup_edge(t,z)
            hole = old['ringout_intervals'] or old['lead_opened_intervals']
            if not hole and not old['texture_onset_intervals']:
                hole = old['allowed_onset_intervals']
            if precise and state=='active' and hole and t<terminal:
                key = (hole['start_tick'],hole['end_tick'])
                if key not in holes:
                    holes[key] = microhole(hole,measured,clock)
                restored = holes[key]
            if old['rest_intervals'] and not pickup:
                state = 'ambient_rest'
            elif old['ringout_intervals'] and not restored:
                state = 'ringout'
            elif old['lead_opened_intervals'] and state=='active' and not restored:
                state = 'lead_only'
            elif state=='active' and not old['texture_onset_intervals'] and old['allowed_onset_intervals'] and not restored:
                state = 'lead_only'
        if precise:
            if old['rest_intervals'] or any(a<=t<end for a,end in quiet) or any(a<=t<z for a,z in empty_recovery):
                state = 'ambient_rest'
            elif t>=terminal:
                state = 'ringout'
            elif source_closures:
                closed = {r['reason'] for r in source_closures if r['start_tick'] <= t < r['end_tick']}
                if closed:
                    state = 'ambient_rest' if closed - {'ringout'} else 'ringout'
            if restored and state=='active':
                restored_attacks.update(r['start_us']/US for r in measured if t<=r['start_tick']<z)
        add(timeline,dict(state=state),t,z)
        names = dict(ambient_rest=['rest_intervals'],ringout=['ringout_intervals'],
                     lead_only=['allowed_onset_intervals','lead_opened_intervals'],
                     active=['allowed_onset_intervals','texture_onset_intervals'])[state]
        for k in names:
            # 词尾可延入器乐段。原门控尚未开始的部分只供唱段逐声交接使用。
            if (s and not pickup and not restored and not old['allowed_onset_intervals']
                    and (not precise or not any(t<=r['start_tick']<z for r in measured))
                    and s.get('section_status')!='analyzed_empty'
                    and k in ('allowed_onset_intervals','texture_onset_intervals')):
                continue
            fields = {a:b for a,b in (old[k] or attrs).items() if a not in
                      ('start_tick','end_tick','start_seconds','end_seconds')}
            add(gate[k],fields,t,z,old[k])
    # 保留冻结声部的空主奏结论。另记非主奏的真实攻击与持续音，供两种乐器使用。
    activity = {}
    if precise:
        gate['timeline_v38'] = timeline
    tail = plan.get('tail_attacks',())
    alignment = {}
    if uses_v310_plan(version):
        from accompaniment_plan_v310 import accepted_guitar, bar_index, grid_slot, onset_slot as fine_slot
        bars = plan['bars']
        starts = [b['start_tick'] for b in bars]
        picking = {r['id']:r for r in accepted_guitar(snapshot,clock,include_repeats=version==7)}
        repeats = set(plan['repeated_support'])
        if uses_v311_plan(version):
            alignment = {(r['observation_ref'], r['family']): r['start_tick'] for r in plan['bar_alignments']}

    def aligned_tick(row):
        r = picking.get(row['id'], row)
        return alignment.get((r['id'], r['family']), row['start_tick'])

    def eligible(row, a, z):
        if uses_v310_plan(version):
            ident = row['id']
            if ident not in attacks and ident not in picking:
                return False
            r = picking.get(ident,row)
            raw = clock.tick(r['start_us']/US)
            proposed = alignment.get((ident,r['family']))
            i = bar_index(bars,starts,raw if proposed is None else proposed)
            if i is None:
                return False
            b = bars[i]
            grid = b['picking_grid']
            return fine_slot(gate,clock,r['start_us'],grid_slot(b,raw,grid) if proposed is None else proposed,grid=grid,
                             lead=ident not in repeats,
                             bounds=(max(a,b['start_tick']),min(z,b['end_tick']))) is not None
        if row['id'] not in attacks:
            return False
        if precise:
            return onset_slot(gate,clock,row['start_us'],round(clock.tick(row['start_us']/US)/120)*120,
                              lead=True,bounds=(a,z)) is not None
        return allowed(timeline,round(row['start_tick']/120)*120,True)

    for section in sections:
        a,z = section['start_tick'],section['end_tick']
        status = section.get('section_status')
        local = [r for r in candidates if (aligned_tick(r) if alignment else r['start_tick'])<z and r['end_tick']>a]
        new = [r['id'] for r in local if (aligned_tick(r) if alignment else r['start_tick'])>=a and eligible(r,a,z)]
        sustained = [r['id'] for r in local if r['start_tick']<a and r['sustain_db']>-85
                     and r['contrast_db']>=3 and r['family'] not in NON_PITCHED_FAMILIES]
        texture = []
        for n in tail:
            t = round(n['start_tick']/120)*120
            if precise and a<=n['start_tick']<z:
                t = onset_slot(gate,clock,n['start_us'],t,bounds=(a,z))
            if (section['kind']=='outro' and t is not None and a<=t<z and allowed(timeline,t)
                    and hit(gate['texture_onset_intervals'],t)):
                texture.append(n['ref'])
                gate.setdefault('texture_attacks',[]).append(n['start_us']/US)
                if not hit(gate.get('texture_activity_intervals',()),t):
                    end = min(t+120,z,hit(timeline,t)['end_tick'])
                    gate.setdefault('texture_activity_intervals',[]).append(dict(
                        section=section['kind'],section_id=section['section_id'],start_tick=t,end_tick=end,
                        start_seconds=clock.seconds(t),end_seconds=clock.seconds(end)))
        activity[section['section_id']] = dict(source_status=status,attacks=new,sustains=sustained,
            texture_refs=texture,status='analyzed_active' if new or texture else 'ringout' if sustained else status)
    if tail or restored_attacks:
        gate['texture_attacks'] = sorted(set(gate.get('texture_attacks',())) | restored_attacks)
        gate['texture_activity_intervals'] = sorted(gate.get('texture_activity_intervals',()),key=lambda r:r['start_tick'])
    gate['section_activity_v38'] = activity
    gate['measured_ringout_ends_v38'] = [r['end_tick'] for r in raw.get('ringout_intervals',())
        if allowed(intervals,r['end_tick']-1) and allowed(intervals,r['end_tick'])]
    gate['timeline_v38'] = timeline
    gate['shared_plan_digest'] = plan['digest']
    gate['digest'] = fingerprint({k:v for k,v in gate.items() if k!='digest'})
    return gate


def filter_guitar(guitar,timeline, *, precision_gate=None, protected=(), picking_valid=None):
    """按动作整体检查。下扫或上挑每根弦实际起音都必须合法。"""
    from accompaniment_policy import locked, uses_v311_plan, uses_v312_plan
    fixed = set(protected) | {n['start_tick'] for n in guitar['notes'] if locked(guitar,n)}
    excluded = set()
    for e in guitar.get('default_pattern_actions',[]):
        t = e['start_tick']
        offsets = [4*abs(s-e['strings'][0]) for s in e['strings']] if e['kind']=='strum' else [0]
        raw_ok = True
        if precision_gate is not None and 'source_onset_us' in e:
            from accompaniment_plan_v39 import within_recording
            us = e['source_onset_us']
            raw_ok = (within_recording(us,precision_gate['quiet_us'],precision_gate['terminal_start_us'])
                      and not any(round(r['start_seconds']*US)<=us<round(r['end_seconds']*US)
                                  for r in precision_gate['source_rest_intervals']))
        if t not in fixed and (not raw_ok or not all(allowed(timeline,t+d,e.get('verified_lead',False)) for d in offsets)):
            excluded.add(t)
    excluded.update(n['start_tick'] for n in guitar['notes'] if n['start_tick'] not in fixed
                    and not allowed(timeline,n['start_tick'],n.get('role')=='instrumental_melody' or n.get('verified_lead')))
    independent = picking_valid is not None and uses_v311_plan(guitar.get('default_right_hand_policy_version'))
    if independent:
        from default_guitar_song_plan_v27 import is_source_note, rebuild_picking_actions

        rejected = {n['id'] for n in guitar['notes'] if n['start_tick'] not in fixed and is_source_note(n)
                    and not picking_valid(n)}
    elif picking_valid is not None:
        excluded.update(n['start_tick'] for n in guitar['notes'] if n['start_tick'] not in fixed
                        and 'source_picking_ref' in n and not picking_valid(n))
    portable = uses_v312_plan(guitar.get('default_right_hand_policy_version'))
    for key in ('notes','attack_events','default_pattern_actions'):
        guitar[key] = [n for n in guitar.get(key,[]) if n['start_tick'] not in excluded]
    if independent and rejected:
        guitar['notes'] = [n for n in guitar['notes'] if n['id'] not in rejected]
        for e in guitar['attack_events']:
            e['note_ids'] = [i for i in e['note_ids'] if i not in rejected]
        if not portable:
            rebuild_picking_actions(guitar)
    for n in guitar['notes']:
        if n['start_tick'] not in fixed:
            n['end_tick'] = min([n['end_tick']]+[r['start_tick'] for r in timeline
                if r['state']=='ambient_rest' and n['start_tick']<r['start_tick']<n['end_tick']])
    if portable:
        from default_guitar_song_plan_v28 import apply_piano_gate, rebuild_picking_actions

        apply_piano_gate(guitar, timeline, protected=fixed)
        rebuild_picking_actions(guitar)


def piano_allowed(gate,note):
    if 'timeline_v38' not in gate:
        return True
    lead = note['voice_role']=='melody' or note.get('source_lead')
    if 'terminal_start_us' in gate and note.get('origin'):
        lead = note.get('source_lead') and note.get('verified_lead_ref')
    return allowed(gate['timeline_v38'],note['on_tick'],lead)
