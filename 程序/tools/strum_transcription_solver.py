"""全曲逐声求解。原始起音用微秒，谱面与逻辑音符用 tick。"""
from collections import defaultdict
from itertools import combinations
from math import log2
from statistics import median

from accompaniment_arrange import TUNING
from approved_guitar_grips import approved, approved_fingering, chord_key, require_printed
from guitar_performance_actions import action_velocity
from guitar_rhythm_beams import beat_ticks, beat_origin
from strum_transcription_evidence import US, events

GRID = 120
RULES = dict(cluster_min_us=20000,cluster_max_us=70000,strong_prominence=2.2,
             masking_ratio=3.,weak_prominence=.85,local_support=.6,reset_ms=215,
             attack=.35,section_floor=.45,wave_flux=.40,shadow_flux=.36,shadow_ratio=1.55,
             dense_shadow_flux=.45,dense_shadow_ratio=1.15,masked_flux=.38,masked_attack=.70,
             cadence_level=.60,cadence_harmonic_share=.5,cadence_floor=.004,
             acoustic_weight=.40,clear_order=.70,transition_weight=.45,
             pair_min_us=6000,order_span_us=20000,weak_order_weight=.20,
             acoustic_conflict=.30,reverse_beat_prior=.25,revision=4)


def clusters(notes,clock):
    """慢速乐句允许 70 毫秒扫过六弦，快拍和同音再触提前结束一簇。"""
    group = []
    for i,n in enumerate(notes):
        if n['family']!='guitar' and not 24<=n['program']<32:
            continue
        t = n['start_us']
        if group and (t-anchor>limit or t-anchor>=RULES['cluster_min_us'] and
                      any(m['pitch']==n['pitch'] for _,m in group)):
            yield group
            group = []
        if not group:
            anchor = t
            tick = clock.tick(t/US)
            limit = max(RULES['cluster_min_us'],min(RULES['cluster_max_us'],
                        round((clock.seconds(tick+GRID)-t/US)*US*.72)))
        group.append((i,n))
    if group:
        yield group


def project(record,clock,textures=(),extra=(),*,gate=None):
    slots = defaultdict(lambda:dict(peaks=[],notes=[],attacks=[]))
    from accompaniment_plan_v39 import onset_slot
    def at(us):
        t = round(clock.tick(us/US)/GRID)*GRID
        if gate is not None:
            t = onset_slot(gate,clock,us,t)
        return slots[t] if t is not None else None
    for group in clusters(events(record),clock):
        if (slot := at(group[0][1]['start_us'])) is not None:
            slot['notes'].extend(group)
    for i,p in enumerate(record['peaks']):
        if (slot := at(p['time_us'])) is not None:
            slot['peaks'].append((i,p))
    for i,m in enumerate(textures):
        for j,a in enumerate(m.get('attacks',())):
            if a.get('seconds') is not None:
                t = round(a['seconds']*US)
                if a.get('source') in ('drums','bass','vocals'):
                    continue
                pitches = [n['pitch_midi'] for n in a.get('pitches',()) if 'pitch_midi' in n]
                if (slot := at(t)) is not None:
                    slot['attacks'].append((f'attack/{i}/{j}',t,a.get('strength',0),pitches))
    for j,s in enumerate(extra):
        t = round(s*US)
        if (slot := at(t)) is not None:
            slot['attacks'].append((f'texture/{j}',t,0,[]))
    return dict(slots)


def _pitches(chord):
    return {int(s):TUNING[int(s)]+f+chord['capo'] for s,f in chord['frets'].items() if f>=0}


def _peak(slot):
    # 同一格可能容纳多个峰。选通量最大的起音，突出度只在通量相同时打破平局。
    return max(slot['peaks'],key=lambda pair:(pair[1]['raw_flux'],pair[1]['prominence']),
               default=(None,{}))


def _levels(windows,slots):
    """重划后按新小节求峰值。乐段参照跨越收束小节，弱格投票另行断句。"""
    peaks = {t:_peak(slot)[1] for t,slot in slots.items()}
    flux = {t:p.get('raw_flux',0.) for t,p in peaks.items()}
    attacks = {t:max((a[2] for a in slot['attacks']),default=0.) for t,slot in slots.items()}
    groups,previous = [],None
    for bar,_ in windows:
        a,z = bar['start_tick'],bar['end_tick']
        grid = range((a+GRID-1)//GRID*GRID,z,GRID)
        top = max((flux.get(t,0.) for t in grid),default=0.)
        energy = max((peaks.get(t,{}).get('raw_energy',0.) for t in grid),default=0.)
        if previous is None or previous['end_tick']!=a or previous.get('section_ids')!=bar.get('section_ids'):
            groups.append([])
        groups[-1].append((grid,top,energy))
        previous = bar
    for number,group in enumerate(groups):
        typical = median([top for _,top,_ in group if top>0] or [0.])
        body = median([energy for _,_,energy in group if energy>0] or [0.])
        start,stop = group[0][0].start,group[-1][0].stop
        for grid,top,energy in group:
            scale = max(top,RULES['section_floor']*typical)
            dense = sum(attacks.get(t,0.)>=RULES['attack'] for t in grid)>=4
            levels = {}
            for t in grid:
                if t not in slots:
                    continue
                raw = flux[t]
                relative = raw/scale if scale else 0.
                neighbors = [s for s in (t-GRID,t+GRID) if start<=s<stop and flux.get(s,0.)>0]
                # 伴奏轨有足够多的独立起音时，额外比较已核实邻峰和稍强的多音重检。
                shadow = any(
                    (relative<RULES['shadow_flux'] and flux[s]>=RULES['shadow_ratio']*raw)
                    or (dense and relative<RULES['dense_shadow_flux'] and attacks[s]>=RULES['attack']
                        and flux[s]>=RULES['dense_shadow_ratio']*raw) for s in neighbors)
                levels[t] = (relative,shadow,peaks[t].get('raw_energy',0.)/max(body,energy,1e-12))
            yield number,levels


def candidate(t,slot,chord,clock,*,bar_rel_flux=0.,shadow=False,rel_energy=0.,
              cadence_head=False,cadence_tail=False,chord_beat=False,energy_window=None):
    tones = {p%12 for p in _pitches(chord).values()}
    notes = [n for _,n in slot['notes']]
    matching = {n['pitch'] for n in notes if n['pitch']%12 in tones}
    multi = len(matching)>=2 or len({n['pitch'] for n in notes})>=3
    i,peak = _peak(slot)
    prom = peak.get('prominence',0.)
    masked = peak.get('drum_ratio',0.)>RULES['masking_ratio']
    renewed = peak.get('reexcitation',0.)>=1.25
    decaying = peak and peak['reexcitation']<.94 and peak['decay']<.97
    attacks = slot['attacks']
    support = max((a[2] for a in attacks),default=0.)
    attack = support>=RULES['attack']
    chord_notes = {p for a in attacks for p in a[3] if p%12 in tones}
    backing = any(a[0].startswith('texture/') for a in attacks)
    # 先查其他乐器轨自己的瞬态，再判断鼓声。鼓比高并不排斥两轨同时起音。
    audible = bar_rel_flux>=RULES['masked_flux'] and (
        support>=RULES['masked_attack'] or renewed or multi or chord_beat)
    head = cadence_head and (energy_window is not None or attack or multi or (
        rel_energy>=.45 and bar_rel_flux>=.25 and prom>=RULES['weak_prominence']))
    if masked and not audible and not (multi or matching or energy_window):
        return None
    if decaying and not (attack or multi or head or (audible and masked)):
        return None
    if cadence_tail and not multi and support<RULES['masked_attack'] and (
            bar_rel_flux<RULES['wave_flux'] or rel_energy<.45 or not renewed):
        return None

    # 局部再激发比在延音的波谷附近可能很大。只有全小节也显著的峰才可单独立证。
    wave = bar_rel_flux>=RULES['wave_flux'] and prom>=RULES['strong_prominence']
    strong = wave or (prom>=RULES['strong_prominence'] and (multi or attack))
    attack_support = len(chord_notes)>=2 or backing or bool(matching) or renewed or bar_rel_flux>=.30 or prom>=1.
    reliable = strong or multi or head or (masked and audible) or (attack and attack_support)
    if not head and ((multi and shadow and not attack) or (masked and not audible)):
        # 多音模型也会在前一声的延音上再次报音。弱格不能给别的小节投票。
        strong = reliable = False
    weak = (matching or multi or support>.05 or backing or
            bar_rel_flux>=.25 and prom>=RULES['weak_prominence'])
    if not reliable and not weak:
        return None
    refs = [f'note/{j}' for j,_ in slot['notes']] + [a[0] for a in attacks]
    if peak:
        refs.append(f'peak/{i}')
    # 绑定的伴奏攻击给出事件前沿。峰值与多音识别常在前沿之后数毫秒才出现。
    if energy_window and not (attack or multi or wave):
        # 窗口只提供首拍的原录音时间，单独标明依据，不能当成检测到的波形瞬态。
        ref,source = energy_window
        refs.append(ref)
    elif attack and (not strong or backing):
        source = max(attacks,key=lambda a:a[2])[1]
    elif peak and (not masked or not matching) and prom>=RULES['weak_prominence']:
        source = peak['time_us']
    elif notes:
        source = notes[0]['start_us']
    else:
        source = attacks[0][1] if attacks else peak['time_us']
    return dict(tick=t,source=source,refs=refs,peak=peak,notes=notes,chord=chord,
                tier='strong' if strong else 'confirmed' if reliable else 'weak',masked=masked,
                bar_rel_flux=round(bar_rel_flux,6))


def _cadence_energy(bar,shared):
    """只在 v2.2 已确认收束的演唱窗核对首拍的实测能量、时间和后续衰减。"""
    windows = shared.get('harmony_windows',())
    a,z = bar['start_tick'],bar['end_tick']
    local = [(i,w) for i,w in enumerate(windows) if a<=w['start_tick']<z]
    if len(local)<3:
        return None
    i,first = local[0]
    if first['start_tick']!=a or first.get('start_seconds') is None:
        return None
    levels = [w.get('accompaniment_rms',0.) for _,w in local]
    typical = median([w['accompaniment_rms'] for w in windows if w.get('accompaniment_rms',0.)>0] or [0.])
    if (levels[0]<max(RULES['cadence_floor'],typical*RULES['cadence_level'])
            or first.get('harmonic_rms',0.)<levels[0]*RULES['cadence_harmonic_share']
            or first.get('drum_ratio',0.)>=.35 or levels[-1]>.51*levels[0]
            or any(y>=x for x,y in zip(levels,levels[1:]))):
        return None
    return f'harmony_window/{i}',round(first['start_seconds']*US)


def context(bar,shared):
    a,z = bar['start_tick'],bar['end_tick']
    texture = next((m.get('kind') for m in shared.get('measure_textures',()) if a<=m['start_tick']<z),None)
    drums = any(w.get('drum_ratio',0)>=.35 and w.get('drum_rms',0)>=.05
                for w in shared.get('harmony_windows',()) if a<=w['start_tick']<z)
    # 弱扫可能让旧分类在柱式与分解之间抖动，检查实际攻击格再决定是否相连。
    sections = [i for i,s in enumerate(shared.get('sections',())) if a<s['end_tick'] and s['start_tick']<z]
    energy = _cadence_energy(bar,shared) if bar.get('cadence') and texture!='silence' else None
    return dict(bar,drums=drums,section_ids=sections,energy_window=energy,
                texture='silence' if texture=='silence' else 'active')


def select(bars):
    """只对有独立弱攻击的格子借用邻节证据。突变两侧分开计票。"""
    groups = []
    for b in bars:
        b['profile'] = {c['tick']-b['start_tick'] for c in b['candidates'] if c['tier']!='weak'}
        if groups:
            last = groups[-1][-1]
            x,y = last['profile'],b['profile']
            split = (last['end_tick']!=b['start_tick'] or last.get('cadence') or b.get('cadence')
                     or last.get('texture')!=b.get('texture') or last.get('meter')!=b.get('meter')
                     or last.get('section_ids')!=b.get('section_ids')
                     or last.get('drums')!=b.get('drums') or not x or not y
                     or ({0,GRID,2*GRID}<=x)!=({0,GRID,2*GRID}<=y)
                     or len(x^y)>=max(3,.45*len(x|y)))
        if not groups or split:
            groups.append([])
        groups[-1].append(b)
    for group in groups:
        for i,b in enumerate(group):
            others = (group[max(0,i-3):i]+group[i+1:i+4])
            for c in b['candidates']:
                if c['tier']=='weak':
                    hits = sum(c['tick']-b['start_tick'] in n['profile'] for n in others)
                    if hits<2 or hits<len(others)*RULES['local_support']:
                        continue
                    c['tier'] = 'local'
                yield c


def arrival_order(arrivals,*,precise=False):
    """每根弦提供一次（到达微秒、由低到高的序号、权重）。正值支持下扫。"""
    rows = sorted(arrivals)
    votes,active = [],set()
    gap = RULES['pair_min_us']
    for a,b in combinations(rows,2):
        ta,sa,wa = a
        tb,sb,wb = b
        if sa==sb or tb-ta<gap:
            continue
        votes.append(wa*wb*(1 if sb>sa else -1))
        active.update((a,b))
    if not votes:
        return 0.,0,0
    from accompaniment_policy import ordered_total
    total = ordered_total if precise else sum
    vote = total(votes)/len(votes)
    span = max(active)[0]-min(active)[0]
    # 同时触发的两弦加一根晚检的低音也能得到全票。必须实际观察到三弦依次到达。
    ordered = (RULES['order_span_us']<=span<=RULES['cluster_max_us'] and any(
        tb-ta>=gap and tc-tb>=gap and tc-ta>=RULES['order_span_us']
        and (sb-sa)*vote>0 and (sc-sb)*vote>0
        for (ta,sa,_),(tb,sb,_),(tc,sc,_) in combinations(sorted(active),3)))
    return (vote if ordered else vote*RULES['weak_order_weight']),len(active),span


def _pitch_order(notes,pitches,*,precise=False):
    # 同弦重检只保留一次。优先精确音高，相同匹配距离时取最早到达的记录。
    by_string = {}
    for n in notes:
        p = n['pitch']
        choices = [(abs(q-p),s) for s,q in pitches.items() if (q-p)%12==0 and abs(q-p)<=12]
        if choices:
            d,s = min(choices)
            row = d,n['start_us']
            by_string[s] = min(row,by_string.get(s,row))
    return arrival_order(((t,-s,1. if d==0 else .45) for s,(d,t) in by_string.items()),precise=precise)


def pitch_order_score(notes,pitches,*,precise=False):
    return _pitch_order(notes,pitches,precise=precise)[0]


def _color(peak):
    return log2(max(.01,peak['high_low_ratio']))


def acoustic_score(peak,center=None):
    """同一乐段的拨片音头可能普遍早于琴体共振，只比较偏离中位数的部分。"""
    if not peak or center is None:
        return 0.
    lag = max(-1,min(1,(peak['high_minus_low_us']-center[0])/16000))
    color = max(-1,min(1,(_color(peak)-center[1])/3))
    return (.82*lag-.18*color)/max(1.,peak['drum_ratio']*.5)


def motion_score(previous,current,dt,ms):
    if previous is None or dt>480:
        return .42 if current=='down' else 0.
    if dt==GRID or ms<145:
        return (1 if previous!=current else -1)*max(.7,min(2.2,210/max(1,ms)))
    if dt==3*GRID:
        return .4 if current!=previous else 0.
    reset = min(1,ms/RULES['reset_ms'])
    return (.65*reset if current=='down' else 0.) - (1-reset if previous==current else 0.)


def _source_shape(chord,observed,printed):
    # 同名的常用转位中，只在原声精确匹配更多弦音时才换参照指型。
    def hits(pitches):
        return len(observed.intersection(pitches.values()))
    best = printed
    for frets in approved().get(chord_key(chord['shape_name']),{}):
        pitches = {s:TUNING[s]+f+chord['capo'] for s,f in zip(range(6,0,-1),frets) if 0<=f<=12}
        if hits(pitches)>hits(best):
            best = pitches
    return best


def _direction_context(rows,clock):
    peaks,phases = defaultdict(list),defaultdict(set)
    for c in rows:
        group = c.get('group',0)
        if c['peak']:
            peaks[group].append(c['peak'])
        origin = c['origin'] if 'origin' in c else c['tick']//clock.bar_ticks*clock.bar_ticks
        c['phase'] = (c['tick']-origin)//GRID
        c['bar_key'] = (group,origin)
        phases[c['bar_key']].add(c['phase'])
    centers = {g:(median(p['high_minus_low_us'] for p in ps),median(_color(p) for p in ps))
               for g,ps in peaks.items()}
    # 有奇数十六分格时按十六分摆动。连续八分的反拍上挑，稀疏小节参考相邻小节。
    bars = list(phases)
    sixteenth = {key:any(t%2 for t in phases[key]) for key in bars}
    swing = {}
    for i,key in enumerate(bars):
        nearby = [other for other in bars[max(0,i-1):i+2] if other[0]==key[0] and other!=key]
        swing[key] = sixteenth[key] or (len(phases[key])<=2 and bool(nearby) and all(sixteenth[n] for n in nearby))
    for c in rows:
        c['acoustic'] = acoustic_score(c['peak'],centers.get(c.get('group',0),(0.,0.)))
        phase = c['phase'] % (c.get('beat',480)//GRID)
        c['on_beat'] = phase==0
        if c['on_beat']:
            c['prior'] = 3.6 if c['phase']==0 or c.get('chord_change') else 3.4
        else:
            step = 1 if swing[c['bar_key']] else 2
            c['prior'] = -.75 if phase//step%2 else .75


def _options(c,*,precise=False):
    pitches = _pitches(c['chord'])
    order = sorted(pitches,reverse=True)
    observed = {n['pitch'] for n in c['notes']}
    acoustic = c['acoustic']
    reference = _source_shape(c['chord'],observed,pitches)
    vote,count,span = _pitch_order(c['notes'],reference,precise=precise)
    c['pitch_order_strings'],c['pitch_order_span_us'] = count,span
    # 乐段去偏后的声学方向明显相反时，弦序只作弱辅助。正拍反向仍保留部分下扫先验。
    conflict = vote*acoustic<0 and abs(acoustic)>RULES['acoustic_conflict']
    c['clear_order'] = abs(vote)>=RULES['clear_order'] and not conflict
    if c['clear_order']:
        c['prior'] *= RULES['reverse_beat_prior'] if c['on_beat'] and vote<0 else 0.
    for direction,strings in [('down',order),('down',order[:3]),('up',order[::-1][:3]),('up',order[::-1][:2])]:
        if len(strings)<2:
            continue
        sign = 1 if direction=='down' else -1
        pitch = vote if c['clear_order'] else .7*vote+.3*pitch_order_score(
            c['notes'],{s:pitches[s] for s in strings},precise=precise)
        if conflict:
            pitch *= RULES['weak_order_weight']
        hit = sum(pitches[s] in observed for s in strings)
        light = c['tier']=='local' or 0<len(observed)<=2 and hit==len(observed)
        fit = .23*hit+(.04 if not light else -.06)*len(strings)
        order_score = (5. if c['clear_order'] else 1.)*pitch
        score = fit+sign*(order_score+c['prior']+RULES['acoustic_weight']*acoustic)
        yield direction,strings,pitch,acoustic,score


def directions(rows,clock,*,precise=False):
    """维特比回溯同时确定方向与实际发声弦组。反向累计分给出方向分差。"""
    if not rows:
        return
    _direction_context(rows,clock)
    opts = [list(_options(c,precise=precise)) for c in rows]
    def motion(i,j,k):
        t = rows[i]['tick']
        u = rows[i-1]['tick'] if i else t
        linked = i and rows[i].get('group')==rows[i-1].get('group')
        ms = (clock.seconds(t)-clock.seconds(u))*1000
        return RULES['transition_weight']*motion_score(
            opts[i-1][j][0] if linked else None,opts[i][k][0],t-u,ms)
    scores,parents = [],[]
    for i,choices in enumerate(opts):
        prev = scores[-1] if i else [0.]
        step = [max((v+motion(i,j,k)+op[-1],-j) for j,v in enumerate(prev)) for k,op in enumerate(choices)]
        scores.append([v for v,j in step])
        parents.append([-j for v,j in step])
    k = max(range(len(opts[-1])),key=scores[-1].__getitem__)
    future = [0.]*len(opts[-1])
    for i in reversed(range(len(rows))):
        direction,strings,p,a,_ = opts[i][k]
        j = parents[i][k]
        m = motion(i,j,k)
        margin = scores[i][k]+future[k]-max(scores[i][q]+future[q] for q,o in enumerate(opts[i]) if o[0]!=direction)
        sign = 1 if direction=='down' else -1
        m += sign*rows[i]['prior']
        source = 'hand_motion'
        if rows[i]['clear_order']:
            source = 'pitch_order'
        elif not rows[i]['on_beat']:
            if sign*a>0 and margin<=2*RULES['acoustic_weight']*abs(a):
                source = 'acoustic'
            elif sign*p>0 and margin<=2*abs(p):
                source = 'pitch_order'
        rows[i]['decision'] = dict(direction=direction,strings=strings,direction_source=source,
                                   pitch_order_score=round(p,5),acoustic_score=round(a,5),
                                   pitch_order_strings=rows[i]['pitch_order_strings'],
                                   pitch_order_span_us=rows[i]['pitch_order_span_us'],
                                   clear_order=rows[i]['clear_order'],
                                   motion_score=round(m,5),direction_margin=round(margin,5))
        if i:
            future = [max(op[-1]+future[q]+motion(i,r,q) for q,op in enumerate(opts[i]))
                      for r in range(len(opts[i-1]))]
        k = j


def solve(windows,slots,clock,*,section=None,limits=None,precise=False):
    """windows 每项为小节与其可编辑和弦区间。limits 只按已选动作检查安全边界。"""
    bars = []
    windows = list(windows)
    previous_grip = None
    for (bar,segments),(group,levels) in zip(windows,_levels(windows,slots),strict=True):
        rows = []
        start,end = bar['start_tick'],bar['end_tick']
        beat = beat_ticks(tuple(map(int,bar['meter'].split('/'))))
        origin = beat_origin(start,end,beat,bar.get('pickup'))
        energy_window = bar.get('energy_window')
        if energy_window and round(clock.tick(energy_window[1]/US)/GRID)*GRID!=start:
            energy_window = None
        for a,z,chord in segments:
            grip = (chord['grip_id'],chord['capo'])
            change = previous_grip is not None and grip!=previous_grip
            previous_grip = grip
            for t in range((a+GRID-1)//GRID*GRID,z-GRID+1,GRID):
                measured = energy_window if t==start else None
                if t not in slots and not measured:
                    continue
                relative,shadow,energy = levels.get(t,(0.,False,0.))
                slot = slots[t] if t in slots else dict(peaks=[],attacks=[],notes=[])
                tail = t>start if energy_window is not None else t>=(start+end)/2
                c = candidate(t,slot,chord,clock,bar_rel_flux=relative,shadow=shadow,energy_window=measured,
                              rel_energy=energy,cadence_head=bar.get('cadence') and t==start,
                              cadence_tail=bar.get('cadence') and tail,
                              chord_beat=change and t==a and (t-origin)%beat==0)
                if c:
                    # 门控使用原始攻击，不用同簇中较晚到达的弦音改写抢拍时间。
                    rows.append(dict(c,bar=bar,stop=z,group=group,beat=beat,origin=origin,
                                     chord_change=change and t==a))
        bars.append(dict(bar,candidates=rows))
    selected = list(select(bars))
    playable = []
    for c in selected:
        t,e = c['tick'],c['chord']
        if limits:
            c['stop'] = min(c['stop'],limits(c))
        if c['stop']-t<GRID:
            continue
        frets = {int(s):f for s,f in e['frets'].items()}
        if len(_pitches(e))<2:
            continue
        grip = require_printed(e['shape_name'],[(s,frets.get(s,-1)) for s in range(6,0,-1)],t)
        if grip['id']!=e['grip_id']:
            raise ValueError(f'扫弦指型不符 {t}')
        c['chart'] = approved_fingering(grip)
        playable.append(c)
    directions(playable,clock,precise=precise)
    actions,notes,ringing = [],[],{}
    for i,c in enumerate(playable):
        t,z,b,e = c['tick'],c['stop'],c['bar'],c['chord']
        following = playable[i+1]['tick'] if i+1<len(playable) else z
        # 只有录音显示清楚收音且后面有空档，才提前终止整个弦组。
        if (c['notes'] and c['peak'].get('decay',1)<.2
                and not (b.get('cadence') and t==b['start_tick'])):
            release = max(clock.tick(n['end_us']/US) for n in c['notes'])
            if release+GRID<min(z,following):
                z = min(z,max(t+GRID,round(release/GRID)*GRID))
                for n in ringing.values():
                    n['end_tick'] = min(z,n['end_tick'])
        span = min(z,following)-t
        decision = c['decision']
        ident = ('inst_strum_' if section else 'drh_')+str(t)
        token = 'DA' if decision['direction']=='down' else 'UH'
        beat,origin = c['beat'],c['origin']
        source = 'instrumental_pure_strum' if section else 'default_right_hand_v2'
        action = dict(id=ident,kind='strum',pattern_id='INST_PURE_STRUM' if section else 'TRANSCRIBED_STRUM',
                      source_scope='instrumental' if section else 'vocal',source=source,measure=b['measure'],
                      realization_kind='transcribed_strum',source_onset_us=c['source'],evidence_refs=c['refs'],
                      evidence_tier=c['tier'],bar_rel_flux=c['bar_rel_flux'],
                      start_tick=t,action_span_ticks=span,chord_id=e['chord_id'],
                      token=token,dynamic=b.get('dynamic','mf'),strong=(t-origin)%(2*beat)==0,
                      beat_ticks=beat,beat_origin_tick=origin,note_ids=[],**decision)
        if section:
            action.update(section_id=section['section_id'],source_start_seconds=c['source']/US)
        if any(ref.startswith('harmony_window/') for ref in c['refs']):
            action['onset_source'] = 'cadence_energy_window'
        actions.append(action)
        pitches = _pitches(e)
        for s in action['strings']:
            if s in ringing:
                ringing[s]['end_tick'] = min(t,ringing[s]['end_tick'])
            role = 'bass' if s==max(pitches) else 'harmony'
            n = dict(id=f'{ident}_{s}',start_tick=t,end_tick=z,string=s,fret=pitches[s]-TUNING[s]-e['capo'],
                     finger=c['chart']['fingers'].get(str(s),0),hand_position=c['chart']['position'],
                     pitch_midi=pitches[s],section=section['kind'] if section else 'vocal',source=source,
                     chord_id=e['chord_id'],role=role,default_action_id=ident,right_hand_token=token,
                     right_hand_duration_ticks=span,right_hand_duration_source=source,
                     velocity=action_velocity(action,role))
            if section:
                n.update(section_id=section['section_id'],instrumental_arrangement_v2=True)
            action['note_ids'].append(n['id'])
            notes.append(n)
            ringing[s] = n
    return actions,notes,selected
