"""按整小节相位把默认右手落实到已确认的和弦图。所有发声区间均含起点、不含终点。"""
from accompaniment_arrange import TUNING
from accompaniment_analysis import CHORD_TYPES
from approved_guitar_grips import approved_fingering, require_printed
from default_guitar_patterns import METERS, TIMA, load_patterns, meter_name
from default_guitar_song_plan import plan_song
from guitar_complete_grip_motion import PROTECTED
from guitar_performance_actions import action_velocity
from guitar_section_patterns import ordinary
from harmony_v2_playability import protected_indices
from listening_reviews import for_recording

SOURCE = 'default_right_hand_v2'


def sweep_strings(frets, token):
    """下扫从图中的实际低音开始，上扫从最高发声弦开始。闷弦将弦组分开。"""
    strings = sorted((int(s) for s,f in frets.items() if f >= 0), reverse=token=='DA')
    if not strings:
        return []
    block = [strings[0]]
    for s in strings[1:]:
        if abs(s-block[-1]) != 1:
            break
        block.append(s)
    return (block if token=='DA' else block[:3]) if len(block) >= 2 else []


def _color(event, frets):
    interval = CHORD_TYPES[event['quality']][1]
    return {s for s,f in frets.items() if (TUNING[s]+f+event['capo']-event['root_pc'])%12 == interval}


def half_bar_strings(event, frets):
    bass = max(frets)
    color = _color(event, frets)
    for tail in ((3,2,1),(5,3,2),(4,3,2),(4,2,1),(4,3,1)):
        strings = [bass,*tail]
        if bass > tail[0] and set(tail) <= frets.keys() and (not color or color.intersection(strings)):
            return strings
    # 少于四根发声弦的减和弦或中空指型。每次只拨一根低音弦。
    other = sorted(frets.keys()-{bass}, reverse=True)
    return ([bass]+other+[bass]+other)[:4]


def _sweep_slots(slots, a, z):
    # 换和弦只截断当前位置，保留后续的绝对起音。切分空拍遇新和弦要落下扫。
    local = [(t,token) for t,token,_ in slots if a <= t < z]
    if not local or local[0][0] != a:
        local.insert(0,(a,'DA'))
    elif local[0][1] in ('hold','air'):
        local[0] = (a,'DA')
    return local


def _picking_slots(slots, a, z, event, frets, split):
    bass = max(frets)
    if z-a == 960 and event['end_at']-event['at']==960:
        strings = half_bar_strings(event,frets)
        return [(a+i*240, str(s)) for i,s in enumerate(strings)], strings != [bass,3,2,1]
    if split and z-a < 720:
        color = _color(event,frets)
        roots = {s for s,f in frets.items() if (TUNING[s]+f+event['capo'])%12 == event['root_pc']}
        root = max(roots or {bass})
        candidates = color-{root} or frets.keys()-{root} or {root}
        feature = max({s for s in candidates if TIMA[s]!=TIMA[root]} or candidates)
        if z-a >= 360:
            return [(a,str(root)),(a+240,str(feature))], True
        pair = [root,feature] if TIMA[root]!=TIMA[feature] else [root]
        return [(a,'+'.join(map(str,pair)))], True
    local = [(t,token) for t,token,_ in slots if a <= t < z]
    if not local or local[0][0] > a:
        local.insert(0,(a,'B'))
    elif split:
        local[0] = (a,'B')
    return local, False


def _action(token, frets):
    if token in ('hold','air'):
        return token, [], None, False
    if token in ('DA','UH'):
        block = sweep_strings(frets,token)
        if block:
            return 'strum',block,'down' if token=='DA' else 'up',False
        strings = [max(frets),*sorted(s for s in frets if s < 4 and s != max(frets))[:2]]
        return 'pinch' if len(strings)>1 else 'pluck',strings,None,True
    requested = [max(frets)] if token=='B' else list(map(int,token.split('+')))
    actual = [s for s in requested if s in frets]
    if not actual:
        actual = [min(frets,key=lambda s:(abs(requested[0]-s),s))]
    return 'pinch' if len(actual)>1 else 'pluck',actual,None,actual!=requested


def _windows(project):
    guitar = project['arrangements']['guitar']
    shared = project['shared_analysis']
    sections = shared.get('sections', ())
    protected = protected_indices(project)
    keys = guitar.get('applied_picking_reviews', ())
    blocked = [(r['start_tick'],r['end_tick']) for r in
               (for_recording(shared.get('input_binding',{})).get('picking_reviews',()) if keys else ())
               if r['key'] in keys]
    blocked += [(r['start_tick'],r['end_tick']) for r in guitar.get('notation_regions',())
                if r.get('reason') == 'explicit_selection']
    blocked += [(e['start_tick'], e['start_tick']+e['action_span_ticks'])
                for e in guitar.get('selected_pattern_actions',())]
    blocked += [(s['start_tick'],s['end_tick']) for s in sections if s['kind']!='vocal']
    flags = (*PROTECTED,'manual_locked','user_locked','locked_fields','instrumental_arrangement_v2')
    editable = []
    for i,n in enumerate(guitar['notes']):
        if i not in protected and ordinary(n) and not any(n.get(k) for k in flags):
            editable.append(n)
        else:
            blocked.append((n['start_tick'],n['end_tick']))
    capos = [r['start_tick'] for r in guitar.get('configuration',{}).get('capo_segments',())]
    for index, bar in enumerate(project.get('harmony_v2',{}).get('measures',()),1):
        start,end = bar['start_tick'],bar['end_tick']
        meter = meter_name(bar.get('meter',(4,4)))
        if meter not in METERS:
            continue
        ns = [n for n in editable if start<=n['start_tick']<end]
        if not ns:
            continue
        regions = [(max(start,s['start_tick']),min(end,s['end_tick'])) for s in sections
                   if s['kind']=='vocal' and s['start_tick']<end and start<s['end_tick']] if sections else [(start,end)]
        segments = []
        for e in bar.get('events',()):
            if not e.get('frets') or e.get('root_pc') is None or e.get('sounding_name')=='N.C.':
                continue
            a, z = start+e['at'], start+e['end_at']
            for left,right in regions:
                lo,hi = max(a,left),min(z,right)
                if hi-lo < 120 or any(lo<t<hi for t in capos):
                    continue
                # 保留同一和弦内的复核、手选和跨界持续音，避免修改同一拨弦的部分弦。
                if any(x < hi and lo < y for x,y in blocked):
                    continue
                if any(n['start_tick']<lo<n['end_tick'] and n['start_tick']<start for n in editable):
                    continue
                if lo > a:
                    # 器乐段最后一个符干的时值取决于下一次实际起音。保留原交接拍。
                    lo = min((n['start_tick'] for n in ns if lo<=n['start_tick']<hi),default=hi)
                if any(n['start_tick'] < lo < n['end_tick'] and
                       not any(x<=n['start_tick']<y for x,y,_ in segments) for n in ns):
                    continue
                if any(lo<=n['start_tick']<hi<n['end_tick'] and hi<end and hi==right for n in ns):
                    continue
                if hi-lo >= 120:
                    segments.append((lo,hi,e))
        replaced = [n for n in ns if any(a<=n['start_tick']<z for a,z,_ in segments)]
        if not replaced:
            continue
        n,d = map(int,meter.split('/'))
        full = (not bar.get('pickup') and sum(z-a for a,z,_ in segments)==end-start==n*1920//d)
        row = dict(measure=index,start_tick=start,end_tick=end,meter=meter,full=full,
                   pickup=bool(bar.get('pickup')), ranges=[[a,z] for a,z,_ in segments])
        yield row,segments,replaced


def realize_bar(row, segments, pattern):
    """先在小节坐标系生成模板，再按和弦窗口截取，最后由下一次同弦起音决定收音。"""
    start = row['start_tick']
    total = row['end_tick']-start
    slots = [(start+t,k,d) for t,k,d in pattern.slots(total,row['pickup'])]
    actions, notes = [], []
    for a,z,e in segments:
        frets = {int(s):f for s,f in e['frets'].items() if f>=0}
        grip = require_printed(e['shape_name'],[(s,frets.get(s,-1)) for s in range(6,0,-1)],a)
        if grip['id'] != e['grip_id']:
            raise ValueError(f'和弦指型编号不符 {a}')
        chart = approved_fingering(grip)
        split = e['at']>0 or e['end_at']<total
        fallback = False
        if pattern.strum:
            local = _sweep_slots(slots,a,z)
        else:
            local,fallback = _picking_slots(slots,a,z,e,frets,split)
        # 非完整小节在模板中间结束，最后不足十六分的尾部并入前一个动作。
        local = [(t,k) for i,(t,k) in enumerate(local) if z-t>=120 and (i==0 or t-a>=120)]
        if not pattern.strum and split and e['end_at']-e['at']==960:
            color = _color(e,frets)
            if color and not any(color.intersection(_action(k,frets)[1]) for _,k in local):
                tick,token = local[-1]
                local[-1] = tick,str(max(color))
                fallback = True
        ringing = {}
        for i,(tick,token) in enumerate(local):
            span = (local[i+1][0] if i+1<len(local) else z)-tick
            kind,strings,direction,adapted = _action(token,frets)
            ident = f'drh_{tick}'
            beat = 720 if row['meter']=='6/8' else 480
            strong = (tick-start)%beat==0 and (tick-start)//beat in (0,2)
            event = dict(id=ident,measure=row['measure'],pattern_id=pattern.id,kind=kind,token=token,
                         direction=direction,strings=strings,start_tick=tick,action_span_ticks=span,
                         note_ids=[],chord_id=e['chord_id'],dynamic=row['dynamic'],strong=strong,
                         local_grip_fallback=adapted or fallback)
            actions.append(event)
            row['local_grip_fallback'] |= adapted or fallback
            for s in strings:
                if s in ringing:
                    ringing[s]['end_tick'] = tick
                fret = frets[s]
                role = 'bass' if s==max(frets) else 'harmony'
                n = dict(id=f'{ident}_{s}',start_tick=tick,end_tick=z,string=s,fret=fret,
                         finger=chart['fingers'].get(str(s),0),hand_position=chart['position'],
                         pitch_midi=TUNING[s]+fret+e['capo'],section='vocal',source=SOURCE,
                         chord_id=e['chord_id'],role=role,
                         right_hand_duration_ticks=span,right_hand_duration_source=SOURCE,
                         default_action_id=ident,right_hand_token=token,velocity=action_velocity(event,role))
                event['note_ids'].append(n['id'])
                notes.append(n)
                ringing[s] = n
    return actions,notes


def apply_default_right_hand(project):
    guitar = project['arrangements']['guitar']
    library,digest = load_patterns()
    windows = list(_windows(project))
    plan = plan_song(project,[w[0] for w in windows],library,digest)
    actions,notes,removed = [],[],set()
    for row,segments,old in windows:
        events,played = realize_bar(row,segments,library[row['pattern_id']])
        actions.extend(events)
        notes.extend(played)
        removed.update(n['id'] for n in old)
        kinds = {e['kind'] for e in events}
        category = 'strum' if 'strum' in kinds else 'pinch' if 'pinch' in kinds else 'arpeggio'
        row['category'] = category
        plan[category+'_bar_count'] += 1
        if row['local_grip_fallback']:
            plan['local_fallback_bars'].append(row['measure'])
    attacks = []
    for event in guitar.get('attack_events',()):
        kept = [i for i in event.get('note_ids',()) if i not in removed]
        if kept:
            attacks.append(event if kept==event['note_ids'] else dict(event,note_ids=kept))
    for e in actions:
        if e['note_ids']:
            attacks.append(dict(e,source=SOURCE,stroke=e['direction'],right_hand_duration_source=SOURCE,
                                right_hand_duration_ticks=e['action_span_ticks']))
    notes.extend(n for n in guitar['notes'] if n['id'] not in removed)
    guitar.update(notes=sorted(notes,key=lambda n:n['start_tick']),
                  attack_events=sorted(attacks,key=lambda e:e['start_tick']),
                  default_right_hand_plan=plan,default_pattern_actions=actions,
                  instrumental_techniques=[],pure_strum_sections=[],
                  default_right_hand_policy_version=plan['policy_version'],
                  default_right_hand_config_digest=digest)
    return plan


def solve_default_fingers(guitar, voice):
    """器乐和听审保留原始字典。历史指号缺失或冲突时另存演奏指号和必要的横按。"""
    from guitar_finger_continuity import solve_continuous_fingerings, validate_finger_continuity
    plan = guitar['default_right_hand_plan']
    new = {n['id'] for n in guitar['notes'] if n.get('default_action_id')}
    # 已确认指型已给出整组手指。冻结这组指号可避免对每次六弦齐奏枚举 4**6 种组合。
    view = dict(guitar, locked_note_ids=sorted(new | set(guitar.get('locked_note_ids', ()))))
    solve_continuous_fingerings(view, voice, scopes=new)
    if 'finger_barres' in view:
        guitar['finger_barres'] = view['finger_barres']
    validation = validate_finger_continuity(guitar, voice)
    if not validation['valid']:
        # 只处理未由器乐求解器覆盖的历史音。手工锁定的指号仍受求解器约束。
        view = dict(guitar,notes=[dict(n) for n in guitar['notes']])
        retained = {n['id'] for n in view['notes'] if n['id'] not in new
                    and not n.get('instrumental_arrangement_v2')}
        solve_continuous_fingerings(view,voice,scopes=retained)
        plan['supplemental_fingers'] = {
            n['id']:v['finger'] for n,v in zip(guitar['notes'],view['notes'])
            if n.get('finger')!=v.get('finger')}
        if 'finger_barres' in view:
            guitar['finger_barres'] = view['finger_barres']
        validation = validate_finger_continuity(guitar,voice)
        if not validation['valid']:
            raise ValueError(str(validation['errors'][:4]))
