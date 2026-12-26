"""逐声扫弦与原奏指弹共用乐句、指型、编辑保护范围和原始攻击编号。"""
from collections import defaultdict
from itertools import product, combinations

from accompaniment_analysis import SongClock
from accompaniment_arrange import TUNING
from accompaniment_observations_v38 import project as project_events
from accompaniment_plan_v38 import KEY, allowed
from accompaniment_policy import locked, uses_precise_plan, uses_v310_plan
from guitar_capo import capo_at
from harmony_v2_guitar import _digest
import default_guitar_song_plan_v23 as legacy
from default_guitar_song_plan_v23 import include_transition
from guitar_strum_continuity import observe

POLICY_VERSION = 'v2.4'
RULES = dict(guitar=.65,pairs=.62,triples=.32,match=.72,grid=120,slow_triples=.48,
             power_pairs=.25,max_gap=3*1920,maximum_shift_frets_per_second=24,maximum_span=5,policy_revision=3)


def recognition_config_digest():
    return _digest([POLICY_VERSION,RULES,legacy.recognition_config_digest()])


def window_source(project, *, policy_version=POLICY_VERSION):
    g = project['arrangements']['guitar']
    plan = g.get('default_right_hand_plan',{})
    precise = uses_precise_plan(policy_version)
    if precise:
        from default_guitar_song_plan_v25 import protected_plucks
        blocks,keep = protected_plucks(project)
    if plan.get('policy_version')==policy_version:
        view = dict(g,default_right_hand_plan=dict(plan,policy_version=legacy.POLICY_VERSION))
        project,removed = legacy.window_source(dict(project,arrangements=dict(project['arrangements'],guitar=view)),
                                               protected_ticks=keep if precise else None)
        g = project['arrangements']['guitar']
    else:
        removed = set()
    # 原间奏可能只有自动扒出的主奏，甚至完全没有旧音。按已核准的和弦窗提供编辑锚点，
    # 手选、听审与锁定音仍由原安全窗口排除。虚拟锚点不进入实响音符列表。
    sections = project[KEY]['plan']['effective_sections']
    singing = [s for s in sections if s.get('wordless_vocal')]
    if not singing:
        return project,removed
    from default_guitar_windows_v22 import _regions, _spans
    if not precise:
        blocks = list(_regions(dict(project,shared_analysis=dict(project['shared_analysis'],sections=[]))))
        keep = {n['start_tick'] for n in g['notes'] if locked(g,n) or n['id'] in
                g.get('configuration',{}).get('locked_note_ids',()) or n.get('manual') or n.get('reviewed')}
    notes = []
    for n in g['notes']:
        t = n['start_tick']
        if (t not in keep and any(s['start_tick']<=t<s['end_tick'] for s in singing)
                and not any(a<n['end_tick'] and t<z for a,z in blocks)):
            removed.add(n['id'])
        else:
            notes.append(n)
    for i,x,y,_ in _spans(project):
        if any(s['start_tick']<=x<s['end_tick'] for s in singing):
            notes.append(dict(id=('vocal_window',i,x),start_tick=x,end_tick=x+120,role='harmony',section='vocal'))
    return dict(project,arrangements=dict(project['arrangements'],guitar=dict(g,notes=notes))),removed


def admission(r, continuing, loud):
    """首次准入靠多音簇。强力和弦需要前文的扫弦、局部重击和持续高能量。"""
    if not r['valid']:
        return None
    ticks = sorted(set(r['onsets']))
    regular = len(ticks)>=3 and sum(abs((t-ticks[0]+60)%120-60)<=32 for t in ticks)>=.72*len(ticks)
    dominant = r['guitar_share']>=RULES['guitar'] and r['chord_match']>=RULES['match']
    if dominant:
        if (regular and r['mix_guitar_share']>=.42 and r['r2']>=RULES['pairs']
                and r['r3']>=RULES['triples'] and r['ge3']>=2):
            return 'clear_clusters'
        if r['ge3']>=2 and r['r3']>=RULES['slow_triples']:
            return 'slow_sweeps'
        if continuing and r['ge3']>=1:
            return 'adjacent_sweep'
    if (continuing and loud>0 and r['rms']>=.8*loud and r['r2']>=RULES['power_pairs']
            and r['guitar_share']>=.38 and r['chord_match']>=.65
            and r['ge2']>=2 and len(r['slots'])>=2):
        return 'power_chords'
    return None


def _linked(left,right,prev,curr,timeline):
    a,z = left['ranges'][-1][1],right['ranges'][0][0]
    if z-a>RULES['max_gap'] or prev.get('cadence'):
        return False
    levels = prev['rms'],curr['rms']
    if max(levels)>0 and min(levels)<max(levels)*.33:
        return False
    # 动作在小节线之前已经停止，也不能隔着那段静音继承扫弦资格。
    if any(w['state'] in ('ambient_rest','ringout') and w['start_tick']<z+1 and w['end_tick']>a-1
           for w in timeline):
        return False
    return not any(r.get('guitar_share',0)<.25 and (r.get('piano_share',0)>.6 or
                   r.get('strings_share',0)>.6 and not (b.get('guitar_observed') and not r['strong_drums']))
                   for b,r in ((left,prev),(right,curr)))


def smooth(assignments,details,shared):
    """先保留有独立证据的锚点，后一次性填齐同乐句中的短缺口。补入的小节不参与投票。"""
    precise = shared.get('version')==3
    levels = sorted(r['rms'] for r in details.values() if r['rms']>0)
    loud = levels[len(levels)*3//4] if levels else 0
    routes = {r['start_tick']:r for r in shared['bars']}
    phrases = []
    for b in assignments:
        r = details[b['measure']]
        if not phrases or not _linked(previous,b,last,r,shared['gate']):
            phrases.append([])
        phrases[-1].append((b,r,routes.get(b['start_tick'],dict(style='other'))))
        previous,last = b,r
    proof = []
    for j,phrase in enumerate(phrases):
        decisions = []
        sweeping = False
        for b,r,route in phrase:
            reason = admission(r,sweeping,loud)
            if b.get('nominal_strum') or b['realization_kind']=='transcribed_strum':
                reason = reason or 'accepted_transcription'
            if reason:
                decisions.append(('transcribed_strum',reason))
            elif picking(route):
                decisions.append(('source_picking','source_pattern'))
            elif (precise and route.get('leader')=='guitar' and route.get('style')=='picking'
                  and (route['routes']['guitar']['coverage'] or 0)>=.48 and b.get('guitar_observed')
                  and r['valid'] and not r['strong_drums'] and r['guitar_share']>=.55 and len(r['slots'])>=4):
                decisions.append(('source_picking','verified_guitar_pattern'))
            else:
                decisions.append(('template',None))
            sweeping = bool(reason)
        for i,(b,r,route) in enumerate(phrase):
            kind,reason = decisions[i]
            left = decisions[i-1][0] if i else None
            right = decisions[i+1][0] if i+1<len(phrase) else None
            # 仅在连续的短乐句中以全句投票。长唱段另用前后各两小节防止跨织体传播。
            window = decisions if len(decisions)<=8 else decisions[max(0,i-2):i+3]
            fraction = sum(k=='transcribed_strum' for k,_ in window)/len(window)
            bracket = left==right=='transcribed_strum'
            neighbor = 'transcribed_strum' in (left,right)
            # 单边的低可信候选也须有本小节的和弦簇或节奏重击。真实单音乐器切入时结束。
            context = admission(r,True,loud) if neighbor else None
            pulse = len(r['slots'])>=2 and (r['guitar_share']>=.55 or route.get('leader')=='guitar')
            supported = r['valid'] and (r['ge2']>=1 and r['guitar_share']>=.38 and r['chord_match']>=.6
                                        or pulse and (r['strong_drums'] or route.get('style')=='strum'))
            if kind!='transcribed_strum' and not r.get('cadence'):
                edge = (i==0 or i+1==len(phrase) or not neighbor and fraction>=.5)
                guitar_edge = route.get('leader')=='guitar' and route.get('style')=='strum'
                has_pick = b.get('guitar_observed') or r.get('guitar_count',0)>0
                # Dedicated multi-tone clusters can confirm a sweep in a mixed bar
                # even when the whole-bar pitch inventory calls it picking.
                if (precise and neighbor and fraction>=1/3 and r['valid'] and route.get('leader')=='guitar'
                        and r['ge2']>=6 and r['r2']>=.42 and r['guitar_share']>=.52 and r['chord_match']>=.82):
                    kind,reason = 'transcribed_strum','adjacent_chord_clusters'
                elif (left==right=='source_picking' and not r['strong_drums'] and has_pick
                        and not guitar_edge and not r.get('piano_share',0)>.6):
                    kind,reason = 'source_picking','between_picking'
                elif (edge or neighbor) and guitar_edge and (fraction>=.5 or neighbor):
                    kind,reason = 'transcribed_strum','phrase_majority'
                elif context or bracket and (supported or pulse):
                    kind,reason = 'transcribed_strum',context or 'between_sweeps'
                elif fraction>=.5 and supported:
                    kind,reason = 'transcribed_strum','phrase_majority'
                elif (left==right=='source_picking' and not r['strong_drums']
                      and (r['guitar_share']>=.55 or route.get('leader')=='guitar')):
                    kind,reason = 'source_picking','between_picking'
            if kind!='template':
                b.update(realization_kind=kind,reference_pattern_id=b.get('reference_pattern_id',b['pattern_id']),
                         pattern_id=kind.upper(),continuity_reason=reason)
            proof.append(dict(measure=b['measure'],reason=reason,kind=kind,phrase=j,sweep_share=round(fraction,4)))
    return proof


def nominal_strums(project,bars,library,digest,vocal_strum_evidence,strum_evidence):
    """原分段单独统计鼓组响度和基准窗，新拆出的主唱小节没有投票权。"""
    shared = project[KEY]['plan']
    if not any(s.get('wordless_vocal') for s in shared['effective_sections']):
        return set()
    original = [s for s in shared['structure'] if s['kind']=='vocal']
    copied = []
    for b in bars:
        spans = [[max(a,s['start_tick']),min(z,s['end_tick'])] for a,z in b['ranges'] for s in original
                 if min(z,s['end_tick'])-max(a,s['start_tick'])>=120]
        if spans:
            copied.append(dict(b,ranges=spans,full=b['full'] and sum(z-a for a,z in spans)==b['end_tick']-b['start_tick']))
    if not copied:
        return set()
    view = dict(project,shared_analysis=dict(project['shared_analysis'],sections=shared['structure']))
    prior = legacy.plan_song(view,copied,library,digest,vocal_strum_evidence,strum_evidence=strum_evidence)
    return {b['measure'] for b in prior['bar_assignments'] if b['realization_kind']=='transcribed_strum'}


def plan_song(project,bars,library,digest,vocal_strum_evidence,*,strum_evidence,split_windows=None):
    nominal = nominal_strums(project,bars,library,digest,vocal_strum_evidence,strum_evidence)
    plan = legacy.plan_song(project,bars,library,digest,vocal_strum_evidence,
                            strum_evidence=strum_evidence,split_windows=split_windows)
    assignments = plan['bar_assignments']
    details = observe(project,assignments,vocal_strum_evidence)
    shared = project[KEY]['plan']
    attacks = set(shared['attacks'])
    from accompaniment_plan_v39 import event_rows
    guitar_ticks = [r['start_tick'] for r in event_rows(project[KEY],SongClock(project['accepted_vocal_project']))
                    if r['family']=='guitar' and r['id'] in attacks]
    for b in assignments:
        b['nominal_strum'] = b['measure'] in nominal
        b['guitar_observed'] = any(a<=t<z for a,z in b['ranges'] for t in guitar_ticks)
    proof = smooth(assignments,details,shared)
    continuity = dict(plan['continuity_evidence'],v24=proof,nominal_strums=sorted(nominal),metrics_digest=_digest(details))
    plan.update(policy_version=POLICY_VERSION,recognition_config_digest=recognition_config_digest(),
                shared_plan_digest=shared['digest'],continuity_evidence=continuity,
                continuity_evidence_digest=_digest(continuity),picking_ranges=[])
    return plan


def picking(row):
    return (row['style']=='picking' and row['leader']=='guitar' and
            row['routes']['guitar']['mode'] in ('original_mirror','original_plus_lead'))


def recover(rows, attacks, bars, repeated=None, selected=()):
    from accompaniment_plan_v38 import repeated_support
    if repeated is None:
        rows = list(rows)
        repeated = {n['id'] for n in repeated_support(rows,[r for r in rows if r['id'] in attacks],bars)}
    for r in rows:
        if r['family']!='guitar' or r['id'] not in attacks and r['id'] not in repeated:
            continue
        t = round(r['start_tick']/120)*120
        b = next((b for b in bars if b['start_tick']<=t<b['end_tick']),None)
        if b and (picking(b) or b['measure'] in selected):
            yield dict(r,tick=t,measure=b['measure'],recovered=r['id'] in repeated)


def _lowest_fret(pitch,capo):
    return min((pitch-capo-base for base in TUNING.values() if pitch-capo>=base),default=99)


def _without_overtones(group,position):
    """同次拨弦的弱高八度须同时远离当前手型，才能判为泛音。"""
    by_pitch = {n['pitch']:n for n in group['rows']}
    result = []
    for row in group['rows']:
        lower = by_pitch.get(row['pitch']-12)
        fret = _lowest_fret(row['pitch'],group['capo'])
        if (lower and 'band_db' in row and 'band_db' in lower and row['band_db']<lower['band_db']
                and (fret>7 or fret>position+4)):
            continue
        result.append(row)
    return result


def _shapes(group,rows,limit, *, precise=False):
    """同一时格也枚举缺少个别候选的组合，为下一拍保留可达的低把位路径。"""
    for count in range(len(rows),-1,-1):
        for keep in combinations(rows,count):
            options = [[(s,n['pitch']-group['capo']-base) for s,base in TUNING.items()
                        if 0<=n['pitch']-group['capo']-base<=limit] for n in keep]
            omitted = [n for n in rows if n not in keep]
            from accompaniment_policy import ordered_total
            total = ordered_total if precise else sum
            loss = total(50+5*len(n.get('views',()))+8*(n is rows[0])-
                         .5*_lowest_fret(n['pitch'],group['capo']) for n in omitted)
            for shape in product(*options):
                if len(dict(shape))==len(shape):
                    yield (dict(group,rows=list(keep)),shape,loss)


def solve_phrase(groups,clock=None,configuration=None, *, precise=False, fixed=(), legato_links=None):
    """逐次检查实响占弦及手跨。在相邻起音和收音之间按真实秒差限制左手移动。"""
    from instrumental_fingerstyle_v2 import _positions
    if not groups:
        return []
    config = configuration or {}
    limit = min(12,config.get('maximum_fret',12))
    rate = min(RULES['maximum_shift_frets_per_second'],config.get('maximum_position_change_frets_per_second',24),
               config.get('maximum_shift_frets_per_second',24))
    span = min(RULES['maximum_span'],config.get('maximum_hand_span',5),config.get('maximum_fretted_span',5))
    by_tick = {g['tick']:g for g in groups}
    releases = {r['end_tick'] for g in groups for r in g['rows'] if g['tick']<r['end_tick']<=groups[-1]['tick']}
    capos = {r['start_tick'] for r in config.get('capo_segments',())
             if groups[0]['tick']<=r['start_tick']<=groups[-1]['tick']}
    # 状态保存绝对品位，变调夹变化时才重新换算相对品位。
    states = [(0,(),None,{},None,())]
    previous = None
    capo = groups[0]['capo']
    fixed_starts, fixed_ends = defaultdict(list), defaultdict(list)
    first = groups[0]['tick']
    last = max((r['end_tick'] for g in groups for r in g['rows']),default=first)
    for n in fixed:
        if n['start_tick']<last and first<n['end_tick']:
            fixed_starts[max(first,n['start_tick'])].append(n)
            if n['end_tick']<last:
                fixed_ends[n['end_tick']].append(n['id'])
    held_fixed = {}
    for tick in sorted(by_tick.keys() | releases | capos | fixed_starts.keys() | fixed_ends.keys()):
        for ident in fixed_ends.get(tick,()):
            held_fixed.pop(ident)
        held_fixed.update((n['id'],n) for n in fixed_starts.get(tick,()))
        fixed_strings = {n['string']:n['pitch_midi']-TUNING[n['string']] for n in held_fixed.values()}
        fixed_pitches = {n['pitch_midi'] for n in held_fixed.values()}
        group = by_tick.get(tick)
        if group:
            capo = group['capo']
        elif 'capo_segments' in config:
            capo = capo_at(config,tick)
        now = clock.seconds(tick) if clock is not None else tick/960
        distance = float('inf') if previous is None else rate*(now-previous)+1.e-6
        previous = now
        if group:
            chord = {int(k):v for k,v in group['chord'].get('frets',{}).items()}
            position = min((v for v in chord.values() if v>0),default=1)
            rows = group['rows'] if legato_links is not None else _without_overtones(group,position)
            variants = list(_shapes(group,rows,limit,precise=precise))
        else:
            variants = [(None,(),0)]
        choices = {}
        for cost,prior,hand,history,path,held in states:
            live = {row[0]:row[1:] for row in held if row[2]>tick}
            last_on_string = {row[0]:row[1:] for row in held} if legato_links else {}
            for played,shape,omission in variants:
                ringing = live.copy()
                for r,(s,f) in zip(played['rows'] if played else (),shape):
                    ringing[s] = (f+capo,r['end_tick'],r['id']) if legato_links else (f+capo,r['end_tick'])
                if (fixed_strings.keys() & ringing.keys() or any(TUNING[s]+f in fixed_pitches
                                                                  for s,(f,*_) in ringing.items())):
                    continue
                current = tuple(sorted([*((s,f-capo) for s,(f,*_) in ringing.items()),
                                        *((s,f-capo) for s,f in fixed_strings.items())]))
                positions = _positions(current,20)
                pressed = [f for _,f in current if f>0]
                if not positions or pressed and (max(pressed)>limit or max(pressed)-min(pressed)>span):
                    continue
                strings = tuple(s for s,f in shape)
                loss = cost+omission
                memory = history.copy() if shape else history
                if shape:
                    if precise:
                        from accompaniment_policy import ordered_total
                        loss += ordered_total(.9 for s,f in shape if chord.get(s)!=f)
                    else:
                        loss += sum(.9 for s,f in shape if chord.get(s)!=f)
                    if prior:
                        loss += .22*max(0,abs(prior[0]-strings[0])-1)
                    for r,(s,f) in zip(played['rows'],shape):
                        key = (r['pitch'],capo)
                        loss += (1.4 if memory.get(key,s)!=s else 0)+.04*f
                        prior_note = last_on_string.get(s)
                        if (prior_note and prior_note[1] >= tick
                                and legato_links.get((prior_note[2],r['id']),lambda *_: False)(prior_note[0]-capo,f)):
                            loss -= 24
                        elif s in live and live[s][0]!=f+capo:
                            loss += 2
                        memory[key] = s
                occupancy = tuple((s,*ringing[s]) for s in sorted(ringing))
                for pos in positions:
                    move = abs(pos+capo-hand) if hand is not None else 0
                    if move>distance:
                        continue
                    value = loss+.65*move+.01*pos
                    state = (pos+capo,occupancy)
                    if state not in choices or value<choices[state][0]:
                        trace = (path,played,shape,pos) if shape else path
                        choices[state] = (value,strings or prior,pos+capo,memory,trace,occupancy)
        states = sorted(choices.values(),key=lambda x:x[0])[:64]
    result = []
    trace = states[0][4] if states else None
    while trace:
        trace,played,shape,pos = trace
        result.append((played,shape,pos))
    return list(reversed(result))


def _play(project,plan,spans):
    if not spans:
        return [],[]
    snapshot = project[KEY]
    shared = snapshot['plan']
    guitar = project['arrangements']['guitar']
    voice = project['accepted_vocal_project']
    rows = project_events(snapshot['observations'],SongClock(voice))
    protected = [n for n in guitar['notes'] if locked(guitar,n)]
    by_tick = defaultdict(dict)
    selected = {b['measure'] for b in plan['bar_assignments'] if b['realization_kind']=='source_picking'}
    for r in recover(rows,set(shared['attacks']),shared['bars'],set(shared['repeated_support']),selected):
        t = r['tick']
        if not allowed(shared['gate'],t) or any(n['start_tick']<t+120 and n['end_tick']>t for n in protected):
            continue
        # 先求全句弦序，再按唱段或器乐窗取出本次要写的动作。
        by_tick[t][r['pitch']] = r
    groups = _picking_groups(project, by_tick)
    # 连续求解以保留乐句交界两侧的手位及在响弦。实际输出和搜索使用相同的收音格点。
    stops = {}
    for group in groups:
        t = group['tick']
        stop = min((z for a,z in spans if a<=t<z),default=group['chord'].get('end_tick',t+480))
        stops[t] = stop
        for r in group['rows']:
            r['end_tick'] = min(stop,t+max(120,round((r['end_tick']-t)/120)*120))
    paths = solve_phrase(groups,SongClock(voice),guitar.get('configuration',{}))
    paths = [item for item in paths if any(a<=item[0]['tick'] and item[0]['tick']+120<=z for a,z in spans)]
    return _write_picking(paths, stops)


def _picking_groups(project, by_tick):
    guitar = project['arrangements']['guitar']
    shared = project[KEY]['plan']
    groups = []
    for t,selected in sorted(by_tick.items()):
        b = next(b for b in shared['bars'] if b['start_tick']<=t<b['end_tick'])
        harmony = project['harmony_v2']['measures'][b['measure']-1]
        chord = next((e for e in harmony['events'] if e['at']<=t-b['start_tick']<e['end_at']),{})
        capo = capo_at(guitar,t)
        candidates = [r for p,r in sorted(selected.items()) if 40+capo<=p<=76+capo]
        if len(candidates)>3:
            position = min((f for f in chord.get('frets',{}).values() if f>0),default=1)
            candidates = _without_overtones(dict(rows=candidates,capo=capo),position)
        if candidates:
            groups.append(dict(tick=t,rows=candidates[:2]+candidates[-1:] if len(candidates)>3 else candidates,
                               chord=chord,capo=capo,measure=b['measure']))
    return groups


def _write_picking(paths, stops, *, exact_release=False):
    actions,notes = [],[]
    for i,(group,shape,position) in enumerate(paths):
        t = group['tick']
        stop = stops[t]
        next_tick = min(stop,paths[i+1][0]['tick']) if i+1<len(paths) else stop
        span = next_tick-t
        strings = [s for s,f in shape]
        ident = f'source_pick_{t}'
        token = ''.join(map(str,strings))
        event = dict(id=ident,start_tick=t,pattern_id='SOURCE_PICKING',realization_kind='source_picking',
                     measure=group['measure'],action_span_ticks=span,strings=strings,note_ids=[],
                     chord_id=group['chord'].get('chord_id'),direction=None,token=token,
                     kind='pinch' if len(shape)>1 else 'pluck',dynamic='mp',strong=t%480==0,
                     evidence_refs=[r['id'] for r in group['rows']])
        if exact_release:
            event['picking_grid'] = group['picking_grid']
        actions.append(event)
        for r,(s,f) in zip(group['rows'],shape):
            nid = ident+'_'+str(s)
            event['note_ids'].append(nid)
            end = r['end_tick'] if exact_release else min(stop,t+max(120,round((r['end_tick']-t)/120)*120))
            # 求解器已验证这组同时发声的手跨。只有下一次同弦拨动才提前收音。
            for prev in reversed(notes):
                if prev['string']==s:
                    prev['end_tick'] = min(t,prev['end_tick'])
                    break
            notes.append(dict(id=nid,start_tick=t,end_tick=end,string=s,fret=f,finger=int(f>0),
                              hand_position=position,pitch_midi=r['pitch'],section='vocal',
                              role='bass' if r['pitch']<52 else 'harmony',source='default_right_hand_v2',
                              chord_id=event['chord_id'],default_action_id=ident,right_hand_token=token,
                              right_hand_duration_source='default_right_hand_v2',right_hand_duration_ticks=span,
                              source_picking_ref=r['id'],recovered=bool(r.get('recovered')),velocity=66))
    return actions,notes


def realize(project,plan,windows,record, *, play=_play, independent_notes=False):
    result = legacy.realize(project,plan,windows,record)
    spans = [pair for b,_,_ in windows if b['realization_kind']=='source_picking' for pair in b['ranges']]
    actions,notes = play(project,plan,spans)
    for b,_,_ in windows:
        if b['realization_kind']!='source_picking':
            continue
        local = [e for e in actions if e['measure']==b['measure']]
        played = [n for n in notes if n['picking_measure']==b['measure']] if independent_notes else None
        if not (local or played):
            route = next((r for r in project[KEY]['plan']['bars'] if r['start_tick']==b['start_tick']),{})
            eligible = route and picking(route)
            if route and uses_v310_plan(plan.get('policy_version')):
                from default_guitar_song_plan_v26 import picking_v26
                eligible = picking_v26(route) or b.get('continuity_reason')=='guitar_picking_fallback'
            if not b['full'] and eligible:
                b['confirmed_stop'] = True
                result[b['measure']] = [],[]
            else:
                b.update(realization_kind='template',pattern_id=b['reference_pattern_id'])
                if uses_v310_plan(plan.get('policy_version')):
                    b['picking_grid'] = 120
            continue
        ids = {e['id'] for e in local}
        result[b['measure']] = local,played if independent_notes else [n for n in notes if n['default_action_id'] in ids]
    return result


def bridge(project,gate,ir):
    """用同一求解器接管器乐气口和尾奏。独立主奏与原有人工编辑保留。"""
    g = project['arrangements']['guitar']
    plan = g['default_right_hand_plan']
    shared = project[KEY]['plan']
    from instrumental_pure_strum_v3 import _classify
    from instrumental_arrangement_v2 import _protection
    from guitar_variable_repeat import measure_timeline
    from strum_interlude_v37 import _partners
    bars = measure_timeline(project)
    clock = SongClock(project['accepted_vocal_project'])
    chords = [dict(e,start_tick=b['start_tick']+e['at'],end_tick=b['start_tick']+e['end_at'])
              for b in project['harmony_v2']['measures'] for e in b['events']]
    _,_,protected,fixed,_,manual = _protection(project,clock,ir.get('sections',[]))
    spans = []
    # 资格统计之后再补齐跨界的唱段一侧，不改变原有扫弦分母或交接锚点。
    partial = []
    assignments = {b['measure']:b for b in plan['bar_assignments']}
    for b in shared['bars']:
        if not picking(b):
            continue
        prior = assignments.get(b['measure'],{})
        if prior.get('realization_kind') in ('transcribed_strum','source_picking'):
            continue
        for part in shared['effective_sections']:
            x,z = max(part['start_tick'],b['start_tick']),min(part['end_tick'],b['end_tick'])
            if part['kind']!='vocal' or z-x<120 or x==b['start_tick'] and z==b['end_tick']:
                continue
            # 原分段保留源时间，旧伴奏起音已吸附到 120 tick 网格。把早半格的
            # 自动唱段动作一并替换，真实器乐延音、听审和锁定动作仍阻止覆盖。
            x = min([x]+[n['start_tick'] for n in g['notes'] if n.get('section')=='vocal'
                          and max(b['start_tick'],x-RULES['grid']//2)<=n['start_tick']<x<n['end_tick']])
            if (any(a<z and x<y for a,y in manual)
                    or any(n['start_tick']<z and x<n['end_tick'] and (locked(g,n)
                           or n['start_tick']<x or n.get('manual') or n.get('reviewed')
                           or n['id'] in g.get('configuration',{}).get('locked_note_ids',())) for n in g['notes'])):
                continue
            partial.append((x,z,b))
    for section in ir.get('sections',[]):
        sid = section['section_id']
        if any(p['section_id']==sid for p in shared.get('foreground_phrases',())):
            continue
        # 先复核原整段扫弦资格。一个弱小节内只剩单音时，不让指弹提前占用该段。
        if not _classify(section,ir,g,project['shared_analysis'],chords,bars,clock,
                         manual,fixed,gate,protected,[])['reasons']:
            continue
        if (section['kind']=='interlude' and section['end_tick']-section['start_tick']<=3*1920
                and _partners(plan,section['start_tick'],section['end_tick'])):
            continue
        for b in shared['bars']:
            x,z = max(b['start_tick'],section['start_tick']),min(b['end_tick'],section['end_tick'])
            # 唱段向前对齐的半格由唱段求解，避免旧动作阻塞相邻整段器乐。
            z = min([z]+[a for a,end,_ in partial if x<a<z<=end])
            if any(r.get('section_id')==sid and (r.get('motif_id') or r.get('rescue_verified') or
                   r.get('family') not in ('guitar',None)) and x<=clock.tick(r['start_seconds'])<z
                   for r in ir.get('lead_voice',[])):
                continue
            if z-x<120 or not picking(b) or any(
                    n['start_tick']<z and n['end_tick']>x and (locked(g,n) or n.get('default_action_id'))
                    for n in g['notes']):
                continue
            spans.append([x,z])
    actions,notes = _play(project,plan,spans+[[x,z] for x,z,_ in partial])
    # 主奏专用窗只留与声部分析同音高、同起音的真实单音。禁止低音或和弦模板跟入。
    clock = SongClock(project['accepted_vocal_project'])
    for action in actions:
        t = action['start_tick']
        if allowed(gate['timeline_v38'],t) or len(action['note_ids'])!=1:
            continue
        n = next(n for n in notes if n['id']==action['note_ids'][0])
        if any(r['pitch_midi']==n['pitch_midi'] and r.get('verified_attack') and
               abs(r['start_seconds']-clock.seconds(t))<=.075
               for r in ir.get('lead_voice',())):
            action['verified_lead'] = n['verified_lead'] = True
    ids = {a['id'] for a in actions if allowed(gate['timeline_v38'],a['start_tick'],a.get('verified_lead'))}
    actions = [a for a in actions if a['id'] in ids]
    notes = [n for n in notes if n['default_action_id'] in ids]
    # 仅占用真实还原音的时间，给未由拨弦还原的独立前景音留出位置。
    spans = [[n['start_tick'],n['end_tick']] for n in notes]
    for x,z,b in partial:
        if not any(x<=n['start_tick']<z for n in notes):
            continue
        spans.append([x,z])
        row = assignments.get(b['measure'])
        if not row:
            from default_guitar_patterns import meter_name
            actual = bars[b['measure']-1]
            row = dict(measure=b['measure'],start_tick=b['start_tick'],end_tick=b['end_tick'],
                       full=False,pickup=bool(actual.get('pickup')),meter=meter_name(actual['meter']),
                       dynamic='mp',ranges=[],category='arpeggio',local_grip_fallback=False)
            plan['bar_assignments'].append(row)
            assignments[b['measure']] = row
            plan['arpeggio_bar_count'] += 1
        row.update(realization_kind='source_picking',pattern_id='SOURCE_PICKING',
                   continuity_reason='partial_source',ranges=[[x,z]])
    plan['bar_assignments'].sort(key=lambda b:b['start_tick'])
    plan['picking_ranges'] = spans
    for n in notes:
        if any(x<=n['start_tick']<z for x,z,_ in partial):
            continue
        n['section'] = next((s['kind'] for s in ir['sections'] if s['start_tick']<=n['start_tick']<s['end_tick']),'vocal')
    for k,extra in (('notes',notes),('attack_events',[dict(e,source='default_right_hand_v2',stroke=None,
            right_hand_duration_ticks=e['action_span_ticks'],right_hand_duration_source='default_right_hand_v2')
            for e in actions]),('default_pattern_actions',actions)):
        kept = [n for n in g[k] if not any(a<=n['start_tick']<z for a,z in spans)]
        g[k] = sorted(kept+extra,key=lambda n:n['start_tick'])
