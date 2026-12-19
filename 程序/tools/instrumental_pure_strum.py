"""从已绑定的多音事件识别纯扫弦。谱面共用一个起点，实响逐弦延迟。"""
from collections import Counter

from accompaniment_analysis import CHORD_TYPES
from accompaniment_arrange import TUNING
from approved_guitar_grips import approved_fingering, require_printed
from default_guitar_realization import sweep_strings
from guitar_capo import capo_at
from guitar_performance_actions import instrumental_strum_velocity
from instrumental_entry_gate import instrument_sections
from instrumental_fingerstyle_v2 import containing, pulse
from instrumental_onset_grid import nearest_onset_slot
from polyphonic_ir_v3 import NON_PITCHED_FAMILIES
from voice_decomposition_v3 import _onset_clusters

VERSION = 1
PATTERN = 'INST_PURE_STRUM'
GRID = 120
LEAD_FIELDS = ('id', 'polyphonic_event_id', 'start_tick', 'end_tick', 'pitch_midi',
               'source_request_pitch_midi', 'string', 'fret', 'velocity', 'melody_accent')


def lead_inventory(leads, fixed, sections):
    """保存选好八度、弦品和重音的原主音。冻结音只可逐音保留。"""
    rows = []
    for notes, frozen in ((leads, False), (fixed, True)):
        for n in notes:
            if frozen and n.get('role') != 'instrumental_melody' and not n.get('melody_accent'):
                continue
            section = containing(sections, n['start_tick'])
            if section:
                rows.append(dict(source_id=n.get('source_melody_id', n['id']),
                                 section_id=section['section_id'], frozen=frozen,
                                 **{k: n.get(k) for k in LEAD_FIELDS}))
    return sorted(rows, key=lambda row: (row['start_tick'], row['id']))


def _step_rate(pitches):
    return sum(1 <= abs(a-b) <= 2 for a,b in zip(pitches,pitches[1:])) / max(1,len(pitches)-1)


def _chord_tones(chord):
    if not chord or chord.get('root_pc') is None or chord.get('sounding_name') == 'N.C.':
        return set()
    return {(chord['root_pc']+i) % 12 for i in CHORD_TYPES.get(chord.get('quality'), ())}


def classify(section, ir, textures, chords, bars, clock, *, manual=False):
    """全段统计包含单音簇，实际扫弦仅使用至少两个不同音高的起音。"""
    key = section['section_id']
    a,z = section['start_tick'],section['end_tick']
    meta = ir.get('stream_meta',{}).get(key,{})
    status = ir.get('section_status',{}).get(key,section.get('section_status','no_evidence'))
    lead = [n for n in ir.get('lead_voice',()) if n['section_id']==key]
    inner = [n for n in ir.get('inner_voices',()) if n['section_id']==key]
    events = lead+inner
    pitched = [n for n in events if n.get('family') not in NON_PITCHED_FAMILIES
               and not n.get('percussive_artifact') and not n.get('is_drum')]
    # 与声部分解共用从簇首起算的 48 ms 窗。相同音高的多视图已在上游合并。
    groups = _onset_clusters([dict(start=n['start_seconds'],pitch=n['pitch_midi']) for n in pitched])
    starts = [b['start_tick'] for b in bars]
    grid = dict(start_tick=starts[0], end_tick=bars[-1]['end_tick']) if bars else {}
    clusters, tops, sizes = [], [], []
    hits = tested = 0
    for group in groups:
        seconds = group[0]['start']
        # 先按完整小节量化，禁止最近格点搜索把尾响中的簇搬到开放窗口。
        tick = nearest_onset_slot(clock,seconds,bars,grid,starts)
        pitches = {n['pitch'] for n in group}
        sizes.append(len(pitches))
        tops.append(max(pitches))
        tones = _chord_tones(containing(chords,tick)) if tick is not None else set()
        if tones:
            hits += sum(p % 12 in tones for p in pitches)
            tested += len(pitches)
        clusters.append(dict(start_seconds=seconds,start_tick=tick,size=len(pitches)))
    count = len(groups)
    measures = [m for m in textures if m['start_tick']<z and a<m['end_tick']]
    blocks = sum(m['kind'] in ('block','strum') for m in measures)
    guitar = sum(n.get('family')=='guitar' or n.get('program') in range(24,32) for n in pitched)
    line = sorted(lead,key=lambda n:n['start_seconds'])
    lead_steps = _step_rate([n['pitch_midi'] for n in line])
    separated = (meta.get('mode')=='strum_vs_lead' or meta.get('split_reason')=='strum_vs_lead'
                 or meta.get('was_stereo_split') or str(meta.get('mode','')).startswith('stereo_split')
                 or meta.get('split_reason')=='hard_pan')
    if len(line)>=4 and len(inner)>=4:
        # 老记录可能只保存各音的声像，没有分离模式。
        def pan(rows):
            return sum(n.get('pan',0.) for n in rows)/len(rows)
        separated |= abs(pan(line)-pan(inner)) >= .48
    metrics = dict(cluster_count=count, chord_clusters=sum(n>=2 for n in sizes),
                   mean_cluster_size=sum(sizes)/max(1,count),
                   share_ge3=sum(n>=3 for n in sizes)/max(1,count),
                   share_ge2=sum(n>=2 for n in sizes)/max(1,count), step_rate=_step_rate(tops),
                   guitar_share=guitar/max(1,len(events)), block_share=blocks/max(1,len(measures)),
                   block_measures=blocks, measure_count=len(measures), stream_mode=meta.get('mode'),
                   split_reason=meta.get('split_reason'), stereo_separated=bool(separated),
                   lead_step_rate=lead_steps, rescued=sum(bool(n.get('rescue_verified')) for n in events),
                   chord_match=hits/max(1,tested), chord_hits=hits, chord_tested=tested,
                   section_status=status, manual=manual)
    reasons = [name for name,failed in (
        ('few_chords',metrics['chord_clusters']<6),
        ('sparse',metrics['mean_cluster_size']<2.6),
        ('few_triples',metrics['share_ge3']<.55),
        ('few_pairs',metrics['share_ge2']<.80),
        ('stepwise',metrics['step_rate']>.25),
        ('non_guitar',metrics['guitar_share']<.70),
        ('low_block',metrics['block_share']<.55),
        ('independent_lead',separated),
        ('rescued_lead',metrics['rescued']),
        ('lead_steps',len(line)>=5 and lead_steps>=.5),
        ('chord_mismatch',metrics['chord_match']<.75),
        ('no_evidence',status in (None,'no_evidence') or section.get('section_status')=='no_evidence'),
        ('no_pitched_events',not pitched),
        ('manual',manual)) if failed]
    return dict(section_id=key,kind=section['kind'],start_tick=a,end_tick=z,metrics=metrics,
                reasons=reasons,is_pure_strum=not reasons,strum_count=0,dropped_boundary_count=0),clusters


def _blocked(tick,section,gate,protected):
    if tick is None or not section['start_tick'] <= tick < section['end_tick']:
        return 'outside_section'
    if any(a<=tick<z for a,z in protected):
        return 'protected'
    for name in ('rest','ringout','lead_opened'):
        if containing(gate.get(name+'_intervals',()),tick):
            return name
    window = containing(gate.get('texture_onset_intervals',()),tick)
    if not window or window.get('section_id',section['section_id']) != section['section_id']:
        return 'outside_texture'
    return None


def _grip(chord,tick,guitar):
    if (not chord or not chord.get('frets') or not chord.get('grip_id') or not _chord_tones(chord)
            or not chord.get('shape_name') or chord.get('capo') != capo_at(guitar,tick)):
        return None
    frets = {int(s):f for s,f in chord['frets'].items()}
    try:
        grip = require_printed(chord['shape_name'],[(s,frets.get(s,-1)) for s in range(6,0,-1)],tick)
    except ValueError:
        return None
    if not grip or grip['id']!=chord['grip_id']:
        return None
    return approved_fingering(grip)


def _direction(bar,tick,previous):
    beat,origin = pulse(bar)
    phase = (tick-origin)%beat
    strong = not phase and (tick-origin)//beat in (0,2)
    # 正拍向下。密集的十六分反拍连续出现时让右手自然折返。
    up = bool(phase) and (phase%240!=0 or beat==480)
    if up and previous and tick-previous['start_tick']<=360 and previous['direction']=='up':
        up = False
    return ('up' if up else 'down'),strong


def realize(section,clusters,gate,protected,chords,bars,clock,guitar):
    """先筛选真实起音。相距一个十六分的两扫容不下逐弦时差和最短时值。"""
    discarded,shortened = [],[]
    candidates = {}
    def drop(row,reason):
        discarded.append(dict(row,reason=reason))

    for row in clusters:
        tick = row['start_tick']
        reason = _blocked(tick,section,gate,protected)
        if reason:
            drop(row,reason)
        elif row['size']<2:
            drop(row,'singleton')
        elif tick in candidates:
            drop(row,'same_slot')
        else:
            candidates[tick] = row

    stops = [section['end_tick'],clock.total_ticks,bars[-1]['end_tick']]
    stops.extend(r['start_tick'] for r in gate.get('rest_intervals',()))
    stops.extend(a for a,z in protected)
    stops.extend(c['start_tick'] for c in guitar.get('configuration',{}).get('capo_segments',()))
    viable = []
    for tick,row in sorted(candidates.items()):
        chord = containing(chords,tick)
        chart = _grip(chord,tick,guitar)
        if not chart:
            drop(row,'no_grip')
            continue
        stop = min(chord['end_tick'],min(x for x in stops if x>tick))
        window = containing(gate['texture_onset_intervals'],tick)
        # 尾响允许旧弦持续，休止、保护区和换指型则要求先收音。
        limit = 0
        for i in range(6):
            at = tick+4*i
            if at>=window['end_tick'] or _blocked(at,section,gate,protected) or stop-at<GRID:
                break
            limit += 1
        if limit<2:
            drop(row,'expanded_boundary' if _blocked(tick+4,section,gate,protected) else 'short_release')
            continue
        bar = containing(bars,tick)
        beat,origin = pulse(bar)
        weight = 2 if (tick-origin)%beat==0 else 1 if (tick-origin)%240==0 else 0
        viable.append((tick,row,chord,chart,stop,limit,bar,weight))

    # 先最大化保留的实测次数，再优先正拍、强八分。只从原候选中取子集。
    best = [(0,0)]
    parents = []
    for i,(tick,*_,weight) in enumerate(viable):
        prev = i
        while prev and tick-viable[prev-1][0]<GRID+4:
            prev -= 1
        take = (best[prev][0]+1,best[prev][1]+weight)
        parents.append(prev if take>best[-1] else None)
        best.append(max(take,best[-1]))
    keep = set()
    i = len(viable)
    while i:
        parent = parents[i-1]
        if parent is not None:
            keep.add(i-1)
            i = parent
        else:
            i -= 1
    actions,notes = [],[]
    selected = sorted(keep)
    following = {i:viable[j][0] for i,j in zip(selected,selected[1:])}
    for i,(tick,row,chord,chart,stop,limit,bar,_) in enumerate(viable):
        if i not in keep:
            drop(row,'short_gap')
            continue
        stop = min(stop,following.get(i,stop))
        direction,strong = _direction(bar,tick,actions[-1] if actions else None)
        token = 'DA' if direction=='down' else 'UH'
        order = sweep_strings(chord['frets'],token)
        strings = order[:min(limit,1+(stop-tick-GRID)//4)]
        if len(strings)<2:
            drop(row,'no_grip')
            continue
        if len(strings)<len(order):
            shortened.append(dict(start_tick=tick,original=order,strings=strings))
        ident = f'inst_strum_{tick}'
        action = dict(id=ident,source_scope='instrumental',pattern_id=PATTERN,
                      section_id=section['section_id'],measure=bar['number'],kind='strum',token=token,
                      direction=direction,strings=strings,start_tick=tick,action_span_ticks=stop-tick,
                      note_ids=[],chord_id=chord['chord_id'],strong=strong,dynamic='mf',
                      source_start_seconds=row['start_seconds'])
        actions.append(action)
        frets = {int(s):f for s,f in chord['frets'].items() if f>=0}
        for s in strings:
            nid = f'{ident}_{s}'
            action['note_ids'].append(nid)
            notes.append(dict(id=nid,start_tick=tick,end_tick=stop,string=s,fret=frets[s],
                              finger=chart['fingers'].get(str(s),0),hand_position=chart['position'],
                              pitch_midi=TUNING[s]+frets[s]+chord['capo'],section=section['kind'],
                              section_id=section['section_id'],source='instrumental_pure_strum',
                              instrumental_arrangement_v2=True,role='bass' if s==max(frets) else 'harmony',
                              chord_id=chord['chord_id'],default_action_id=ident,right_hand_token=token,
                              velocity=instrumental_strum_velocity(action)))
    counts = Counter(row['reason'] for row in discarded)
    boundary = len(discarded)-sum(counts[k] for k in ('singleton','same_slot','short_gap','no_grip'))
    section.update(strum_count=len(actions),dropped_boundary_count=boundary,discard_counts=dict(counts),
                   discarded_clusters=sorted(discarded,key=lambda r:r['start_seconds']),shortened=shortened)
    return actions,notes


def sweep_diagrams(guitar,charts):
    diagrams = [d for d in guitar.get('fingering_diagrams',()) if d.get('source')!='instrumental_pure_strum']
    sections = {s['section_id']:s for s in guitar['pure_strum_sections']}
    groups = {}
    for action in guitar['default_pattern_actions']:
        if action['pattern_id']!=PATTERN:
            continue
        key = action['section_id'],action['chord_id']
        if key not in groups:
            tick = action['start_tick']
            groups[key] = dict(charts[key[1]],id=f'inst_diagram_{tick}',start_tick=tick,
                               section=sections[key[0]]['kind'],source='instrumental_pure_strum')
        groups[key]['end_tick'] = action['start_tick']+action['action_span_ticks']
    return sorted([*diagrams,*groups.values()],key=lambda d:d['start_tick'])


def _replacement(n):
    return dict(n,reason='replaced_by_pure_strum')


def plan(shared,ir,gate,guitar,bars,clock,chords,protected,manual,leads,fixed):
    """先冻结原主音清单，再为每个器乐段独立计算候选和动作。"""
    by_span = {(s['start_tick'],s['end_tick']):s for s in ir.get('sections',())}
    sections = []
    for s in instrument_sections(shared,clock):
        bound = by_span.get((s['start_tick'],s['end_tick']),{})
        key = bound.get('section_id',s['section_id'])
        status = bound.get('section_status',ir.get('section_status',{}).get(key,'no_evidence'))
        sections.append(dict(s,section_id=key,section_status=status))
    inventory = lead_inventory(leads,fixed,sections)
    diagnostics,accepted,actions,notes = [],[],[],[]
    for s in sections:
        a,z = s['start_tick'],s['end_tick']
        locked = any(x<z and a<y for x,y in manual)
        frozen = ir.get('strum_before_recovery', {}).get(s['section_id'])
        if frozen and not locked:
            row,clusters = dict(frozen['row'], reasons=list(frozen['row']['reasons'])),frozen['clusters']
        else:
            row,clusters = classify(s,ir,shared.get('measure_textures',()),chords,bars,clock,manual=locked)
        diagnostics.append(row)
        if not row['is_pure_strum']:
            continue
        gestures,played = realize(row,clusters,gate,protected,chords,bars,clock,guitar)
        if not gestures:
            row['is_pure_strum'] = False
            row['reasons'].append('no_playable_sweep')
            continue
        replaced = [_replacement(n) for n in inventory if n['section_id']==s['section_id'] and not n['frozen']]
        accepted.append(dict(row,replaced_by_pure_strum=replaced))
        actions.extend(gestures)
        notes.extend(played)
    audit = dict(pure_strum_policy_version=VERSION,pre_classification_leads=inventory,
                 pure_strum_sections=accepted,pure_strum_diagnostics=diagnostics,
                 pure_strum_protected=[list(span) for span in protected])
    return audit,actions,notes


def verify(guitar,report,by_id,events):
    """清单独立于最终诊断。替换须逐项属于通过分类且有真实扫弦的段落。"""
    from harmony_v2_guitar import _digest
    from guitar_pattern_performance import performance_notes

    if 'pure_strum_policy_version' not in report:
        if guitar.get('pure_strum_sections') or guitar.get('instrumental_arrangement_v2',{}).get('pure_strum_policy_version'):
            raise ValueError('器乐扫弦缺少分类前主音清单')
        return
    sections = report.get('pure_strum_sections')
    inventory = report.get('pre_classification_leads')
    if (report['pure_strum_policy_version']!=VERSION or sections is None or inventory is None
            or sections!=guitar.get('pure_strum_sections')):
        raise ValueError('器乐扫弦段落或分类前主音清单不符')
    gate = report['replay']['evidence']['gate']
    expected = [r for r in report['pure_strum_diagnostics'] if r['is_pure_strum']]
    if [{k:v for k,v in r.items() if k!='replaced_by_pure_strum'} for r in sections]!=expected:
        raise ValueError('器乐扫弦分类结果不符')
    actions = [e for e in guitar.get('default_pattern_actions',()) if e.get('pattern_id')==PATTERN]
    ids = {i for e in actions for i in e['note_ids']}
    if ids!={nid for nid,n in by_id.items() if n.get('source')=='instrumental_pure_strum'}:
        raise ValueError('纯扫弦音符与动作清单不符')
    if actions:
        previous_end = 0
        for e in guitar['default_pattern_actions']:
            if e['start_tick']<previous_end:
                raise ValueError('扫弦与其他默认动作重叠')
            previous_end = e['start_tick']+e['action_span_ticks']
    played = {n['id']:n for n in performance_notes(guitar)} if actions else {}
    replaced = set()
    for section in sections:
        key = section['section_id']
        rows = [_replacement(n) for n in inventory if n['section_id']==key and not n['frozen']]
        if (section['reasons'] or section.get('replaced_by_pure_strum')!=rows
                or any(n['id'] in by_id or not section['start_tick']<=n['start_tick']<section['end_tick']
                       for n in rows)):
            raise ValueError('器乐扫弦替换的原曲主音或重音不符')
        replaced.update(n['id'] for n in rows)
        local = [e for e in actions if e['section_id']==key]
        if not local or len(local)!=section['strum_count']:
            raise ValueError('器乐扫弦次数不符')
        for action in local:
            tick,order = action['start_tick'],action['strings']
            if (action['kind']!='strum' or action['source_scope']!='instrumental'
                    or not section['start_tick']<=tick<tick+action['action_span_ticks']<=section['end_tick']
                    or action['action_span_ticks']<GRID or len(order)<2
                    or any(abs(x-y)!=1 for x,y in zip(order,order[1:]))
                    or not any(e.get('id')==action['id'] and e['note_ids']==action['note_ids']
                               and e.get('stroke')==action['direction'] for e in events[tick])):
                raise ValueError(f'器乐扫弦动作或弦序不符 {tick}')
            for nid in action['note_ids']:
                n = played[nid]
                t = n['start_tick']
                if (_blocked(t,section,gate,report['pure_strum_protected']) or n['end_tick']-t<GRID
                        or n['end_tick']!=tick+action['action_span_ticks']):
                    raise ValueError(f'器乐扫弦展开后越界 {nid}')
    for original in inventory:
        if original['id'] not in replaced:
            n = by_id.get(original['id'])
            if (n is None or any(n.get(k)!=original[k] for k in LEAD_FIELDS)
                    or n.get('source_melody_id',n['id'])!=original['source_id']):
                raise ValueError(f"分类前原曲主音或重音 {original['id']} 与最终动作不符")
    if (sum(s['strum_count'] for s in sections)!=len(actions)
            or report.get('digest')!=guitar['instrumental_arrangement_v2']['digest']
            or report['digest']!=_digest({k:v for k,v in report.items() if k not in ('digest','replay')})):
        raise ValueError('器乐扫弦动作或原曲重音审计摘要不符')
