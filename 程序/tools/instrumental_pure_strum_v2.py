"""最终声部分解之后才决定是否整段换成纯扫弦。保留冻结的转录统计。"""
from bisect import bisect_left
from collections import Counter, defaultdict
from copy import deepcopy

import instrumental_pure_strum as legacy
from accompaniment_policy import locked
from harmony_v2_guitar import _digest
from instrumental_entry_gate import instrument_sections
from instrumental_fingerstyle_v2 import containing
from instrumental_onset_grid import nearest_onset_slot

VERSION = 2
PATTERN = legacy.PATTERN
LIGHT = dict(cluster_count=24, chord_clusters=16, guitar_share=.90, mean_cluster_size=2.30,
             share_ge2=.80, share_ge3=.35, chord_match=.78, chord_tested=36,
             active_measures=4, active_block_share=.40)
RELAXED = ('sparse', 'few_triples', 'low_block')
RULES = dict(step_rate=.20, lead_step_rate=.30, dense_bars=4, clusters_per_bar=4,
             support=2, min_strength=.35, pitch_weight=.25, tolerance=.070, full_count=3)


def pure_strum_config_digest():
    return _digest([VERSION, LIGHT, RELAXED, RULES, legacy.VERSION, legacy.GRID])


def _protection(section, ir, guitar, manual, fixed):
    key = section['section_id']
    a,z = section['start_tick'],section['end_tick']
    def local(n):
        return n.get('section_id',key) == key
    def overlaps(n):
        return n['start_tick'] < z and a < n['end_tick']
    if (any(x < z and a < y for x,y in manual)
            or any(overlaps(n) and locked(guitar,n) for n in guitar.get('notes',()))
            or any(overlaps(n) and (locked(guitar,n) or n.get('recovered_by') or n.get('rescue_verified')
                                     or n.get('motif_id')) for n in fixed)
            or any(a <= e['start_tick'] < z for e in guitar.get('selected_pattern_actions',()))):
        yield 'manual'
    leads = [n for n in ir.get('lead_voice',()) if local(n)]
    events = leads + [n for n in ir.get('inner_voices',()) if local(n)]
    markers = [n for n in ir.get('verified_lead_attacks',()) if local(n)]
    if any(local(m) for m in ir.get('motif_voices',())) or any(n.get('motif_id') for n in leads):
        yield 'motif'
    if any(n.get('rescue_verified') for n in events+markers):
        yield 'rescued_lead'
    if any(n.get('recovered_by') for n in events+markers):
        yield 'recovered_lead'
    meta = ir.get('stream_meta',{}).get(key,{})
    def separated(m):
        mode = str(m.get('mode',m.get('stream_mode','')))
        return (m.get('independent_lead') or m.get('stereo_separated') or m.get('was_stereo_split')
                or m.get('split_reason') in ('strum_vs_lead','hard_pan')
                or mode.startswith('stereo_split') or mode in ('strum_vs_lead','stereo_separated'))
    if (separated(meta) or ir.get('stereo_separated') is True or any(map(separated,meta.get('foreground_windows',())))
            or any(map(separated,events)) or section.get('stereo_separated')):
        yield 'independent_lead'
    if section.get('section_status') != 'analyzed_active' or not events:
        yield 'no_evidence'


def _allowed(gate, tick, key):
    return any(w.get('section_id',key)==key and w['start_tick'] <= tick < w['end_tick']
               for w in gate.get('allowed_onset_intervals',()))


def _rhythm(row, clusters, textures, gate, bars, clock, protected):
    """把谱面格点和原录音的攻击时刻投影到同一拍轴。旧小节号不参与匹配。"""
    start,end = row['start_tick'],row['end_tick']
    starts = [b['start_tick'] for b in bars]
    grid = dict(start_tick=starts[0],end_tick=bars[-1]['end_tick'])
    local = {b['number']:dict(bar=b, multi=set(), attacks=[], peak=0., kinds=Counter(), heard=set())
             for b in bars if b['start_tick'] < end and start < b['end_tick']}
    def locate(t):
        if t is None or not start <= t < end:
            return None
        # 没有合法的起音窗仍要计入覆盖检查，只有确认的休止、尾响或保留音能排除。
        if legacy._blocked(t,row,gate,protected) in ('protected','rest','ringout','lead_opened'):
            return None
        b = containing(bars,t)
        return local[b['number']] if b else None
    def project(seconds):
        if not clock.seconds(start) <= seconds < clock.seconds(end):
            return None
        return nearest_onset_slot(clock,seconds,bars,grid,starts)

    profile = defaultdict(set)
    for c in clusters:
        t = c['start_tick']
        item = locate(t)
        if item and c['size'] >= 2:
            b = item['bar']
            offset = t-b['start_tick']
            item['multi'].add(offset)
            profile[offset].add(b['number'])
    gates = sorted(gate.get('texture_attacks',()))
    for seconds in gates:
        t = project(seconds)
        item = locate(t)
        if item:
            item['heard'].add(t)
    for texture in textures:
        kind = texture.get('kind')
        for attack in texture.get('attacks',()):
            seconds = attack.get('seconds')
            if seconds is None:
                continue
            t = project(seconds)
            item = locate(t)
            if item:
                item['peak'] = max(item['peak'],attack.get('strength',0))
                item['kinds'][kind] += 1
                item['heard'].add(t)
                pos = bisect_left(gates,seconds)
                if any(abs(seconds-s) <= RULES['tolerance'] for s in gates[max(0,pos-1):pos+1]):
                    item['attacks'].append((t,attack))
        # 旧分析有时只存织体区间。仅按实际重叠长度投票，必须另有起音才计作活动。
        if not texture.get('attacks'):
            def edge(k):
                if texture.get(k+'_seconds') is not None:
                    return clock.tick(texture[k+'_seconds'])
                return texture.get(k+'_tick',0)
            for item in local.values():
                b = item['bar']
                overlap = min(edge('end'),b['end_tick'],end)-max(edge('start'),b['start_tick'],start)
                if overlap > 0:
                    item['kinds'][kind] += overlap
    active = [v for v in local.values() if v['heard'] or v['multi']]
    blocks = sum(bool(v['kinds']) and v['kinds'].most_common(1)[0][0] in ('block','strum') for v in active)
    dense = [v for v in active if len(v['multi']) >= RULES['clusters_per_bar']]
    repeating = [v for v in dense if sum(len(profile[t]) > RULES['support'] for t in v['multi']) >= 2]
    row.update(active_measures=len(active), active_block_share=blocks/max(1,len(active)),
               repeating_measures=[v['bar']['number'] for v in repeating],
               rhythm_profile=[dict(offset=t,measures=sorted(ns)) for t,ns in sorted(profile.items())])
    return active,profile


def _recover(row, active, profile, played, chords, gate, clock, protected):
    counts = Counter(e['measure'] for e in played)
    recovered = {}
    for item in active:
        bar = item['bar']
        number = bar['number']
        attacks = sorted(item['attacks'],key=lambda x:x[1]['seconds'])
        if not attacks:
            continue
        peak = item['peak']
        for t,attack in attacks:
            seconds = attack['seconds']
            raw = clock.tick(seconds)
            if (not peak or attack.get('strength',0) < RULES['min_strength']*peak
                    or legacy._blocked(t,row,gate,protected) or not _allowed(gate,t,row['section_id'])
                    or legacy._blocked(raw,row,gate,protected) or not _allowed(gate,raw,row['section_id'])):
                continue
            offset = t-bar['start_tick']
            support = profile.get(offset,set())-{number}
            chord = containing(chords,t)
            tones = legacy._chord_tones(chord)
            notes = attack.get('pitches',())
            pitches = {n['pitch_midi'] for n in notes if n.get('relative_weight',1.) >= RULES['pitch_weight']}
            matched = {n['pitch_midi']%12 for n in notes} & tones
            prominent = {p%12 for p in pitches} & tones
            if not matched:
                continue
            after_rest = (offset==0 and t==min(item['heard']) and len(item['heard'])>=3
                          and any(0 <= t-w['end_tick'] <= legacy.GRID for w in gate.get('rest_intervals',()))
                          and sum(len(profile.get(x-t,set())-{number}) >= RULES['support']
                                  for x in item['heard'] if x>t) >= 2)
            if not after_rest and (counts[number] >= RULES['full_count'] or len(item['heard']) < 3
                                   or len(support) < RULES['support']
                                   or (len(matched)<2 and not (len(pitches)>=2 and prominent))):
                continue
            evidence = dict(seconds=seconds, chord_id=chord['chord_id'], chord=chord['sounding_name'],
                            gate_seconds=min(gate['texture_attacks'],key=lambda v:abs(v-seconds)),
                            supporting_measures=sorted(support), strength=attack['strength'],
                            matched_classes=sorted(matched), after_rest=after_rest)
            if t not in recovered or evidence['strength'] > recovered[t]['rhythmic_recovery']['strength']:
                recovered[t] = dict(start_tick=t,start_seconds=seconds,size=max(2,len(pitches)),
                                    rhythmic_recovery=evidence)
    return recovered


def _coverage(row, active, actions, protected):
    counts = Counter(e['measure'] for e in actions)
    coverage = []
    for v in active:
        b = v['bar']
        lo,hi = max(row['start_tick'],b['start_tick']),min(row['end_tick'],b['end_tick'])
        for x,y in protected:
            if x <= lo < y:
                lo = y
            if x < hi <= y:
                hi = x
        length = hi-lo
        # 交接处若只剩一个十六分，连两根弦也放不下。弱起只有零散单音时保留静默。
        if length < legacy.GRID+4 or (b.get('pickup') and not v['multi'] and len(v['heard'])<3):
            continue
        attacks = v['heard'] | {b['start_tick']+t for t in v['multi']}
        # 跨段或收束音按实际节奏跨度检查，不把一个长尾音当作整小节节奏。
        full = (not b.get('pickup') and length == b['end_tick']-b['start_tick']
                and len(attacks)>=3 and max(attacks)-min(attacks) >= length/2)
        required = RULES['full_count'] if full else 1
        coverage.append(dict(measure=b['number'],required=required,played=counts[b['number']]))
    row['coverage'] = coverage
    return bool(actions and coverage) and all(c['played']>=c['required'] for c in coverage)


def _candidate(s, ir, gate, guitar, textures, chords, bars, clock, protected, manual, fixed):
    final,clusters = legacy.classify(s,ir,textures,chords,bars,clock)
    frozen = ir.get('strum_before_recovery',{}).get(s['section_id'])
    if frozen:
        row,clusters = deepcopy(frozen['row']),frozen['clusters']
    else:
        row = final
    reasons = set(row['reasons'])
    row.update(v1_reasons=list(row['reasons']),path='light' if reasons else 'v1')
    veto = list(_protection(s,ir,guitar,manual,fixed))
    if final['metrics']['stereo_separated']:
        veto.append('independent_lead')
    if row['metrics'].get('manual') or row['metrics'].get('stereo_separated'):
        veto.append('manual' if row['metrics'].get('manual') else 'independent_lead')
    if not bars or not clusters or not any(c['size']>=2 for c in clusters):
        veto.append('no_polyphony')
    if veto or reasons.difference(RELAXED):
        row.update(is_pure_strum=False,reasons=sorted(reasons.union(veto)))
        return row,[],[]
    active,profile = _rhythm(row,clusters,textures,gate,bars,clock,protected)
    if reasons:
        metrics = dict(row['metrics'],**{k:row[k] for k in ('active_measures','active_block_share')})
        failures = [k for k,limit in LIGHT.items() if metrics[k] < limit]
        if metrics['step_rate'] > RULES['step_rate'] or metrics['lead_step_rate'] >= RULES['lead_step_rate']:
            failures.append('step_rate')
        if len(row['repeating_measures']) < RULES['dense_bars']:
            failures.append('rhythm')
        if failures:
            row.update(is_pure_strum=False,reasons=failures)
            return row,[],[]
    # 取两个起音窗的交集，逐弦展开仍由原有物理求解器完成。
    key = s['section_id']
    windows = [dict(section_id=key,start_tick=max(a['start_tick'],b['start_tick']),
                    end_tick=min(a['end_tick'],b['end_tick']))
               for a in gate.get('allowed_onset_intervals',()) if a.get('section_id',key)==key
               for b in gate.get('texture_onset_intervals',()) if b.get('section_id',key)==key
               if a['start_tick']<b['end_tick'] and b['start_tick']<a['end_tick']]
    limits = dict(gate,texture_onset_intervals=windows)
    args = limits,protected,chords,bars,clock,guitar
    actions,notes = legacy.realize(row,clusters,*args)
    recovered = _recover(row,active,profile,actions,chords,gate,clock,protected)
    for c in clusters:
        if c['size']>=2:
            recovered.pop(c['start_tick'],None)
    if recovered:
        actions,notes = legacy.realize(row,[*clusters,*recovered.values()],*args)
    for e in actions:
        extra = recovered.get(e['start_tick'])
        if extra:
            e['rhythmic_recovery'] = extra['rhythmic_recovery']
    row['rhythmic_recovery'] = [dict(start_tick=e['start_tick'],**e['rhythmic_recovery'])
                                for e in actions if 'rhythmic_recovery' in e]
    covered = _coverage(row,active,actions,protected)
    if row['discard_counts'].get('no_grip'):
        row.update(is_pure_strum=False,strum_count=0,reasons=['no_grip'])
        return row,[],[]
    if not covered:
        row.update(is_pure_strum=False,strum_count=0,reasons=['coverage' if actions else 'no_playable_sweep'])
        return row,[],[]
    row.update(is_pure_strum=True,reasons=[])
    return row,actions,notes


def plan(shared,ir,gate,guitar,bars,clock,chords,protected,manual,leads,fixed):
    bound = {(s['start_tick'],s['end_tick']):s for s in ir.get('sections',())}
    sections = []
    for s in instrument_sections(shared,clock):
        info = bound.get((s['start_tick'],s['end_tick']),{})
        key = info.get('section_id',s['section_id'])
        status = info.get('section_status',ir.get('section_status',{}).get(key,'no_evidence'))
        sections.append(dict(s,section_id=key,section_status=status))
    inventory = legacy.lead_inventory(leads,fixed,sections)
    diagnostics,accepted,actions,notes = [],[],[],[]
    for s in sections:
        row,gestures,played = _candidate(s,ir,gate,guitar,shared.get('measure_textures',()),chords,
                                         bars,clock,protected,manual,fixed)
        diagnostics.append(row)
        if gestures:
            replaced = [legacy._replacement(n) for n in inventory
                        if n['section_id']==s['section_id'] and not n['frozen']]
            accepted.append(dict(row,replaced_by_pure_strum=replaced))
            actions.extend(gestures)
            notes.extend(played)
    audit = dict(pure_strum_policy_version=VERSION,pure_strum_config_digest=pure_strum_config_digest(),
                 pre_classification_leads=inventory,pure_strum_sections=accepted,
                 pure_strum_diagnostics=diagnostics,pure_strum_protected=[list(span) for span in protected])
    return audit,actions,notes


def verify(guitar,report,by_id,events):
    summary = guitar['instrumental_arrangement_v2']
    evidence = report['replay']['evidence']
    if (any(obj.get('pure_strum_policy_version')!=VERSION
            or obj.get('pure_strum_config_digest')!=pure_strum_config_digest()
            for obj in (report,summary,evidence)) or report['digest']!=summary['digest']
            or report['digest']!=_digest({k:v for k,v in report.items() if k not in ('digest','replay')})):
        raise ValueError('纯扫弦策略、配置或报告摘要不符')
    for s in report['pure_strum_sections']:
        local = [e for e in guitar['default_pattern_actions'] if e.get('section_id')==s['section_id']
                 and e.get('pattern_id')==PATTERN]
        sources = [dict(start_tick=e['start_tick'],**e['rhythmic_recovery']) for e in local
                   if 'rhythmic_recovery' in e]
        if (any(e['rhythmic_recovery']['seconds']!=e.get('source_start_seconds')
                or e['rhythmic_recovery']['chord_id']!=e['chord_id']
                or e['rhythmic_recovery']['gate_seconds'] not in evidence['gate']['texture_attacks']
                or abs(e['rhythmic_recovery']['gate_seconds']-e['source_start_seconds'])>RULES['tolerance']
                for e in local if 'rhythmic_recovery' in e)):
            raise ValueError('补扫动作的原曲起音或和弦不符')
        if sources!=s['rhythmic_recovery'] or any(
                not _allowed(evidence['gate'],e['start_tick']+4*i,s['section_id'])
                for e in local for i in range(len(e['strings']))):
            raise ValueError('补扫来源或普通起音窗不符')
    # 已独立验过 v2 的原始摘要。给冻结验证器一个只读视图，复用主音清单及逐弦检查。
    view = dict(report,pure_strum_policy_version=legacy.VERSION)
    view['digest'] = _digest({k:v for k,v in view.items() if k not in ('digest','replay')})
    legacy.verify(dict(guitar,instrumental_arrangement_v2=dict(summary,digest=view['digest'])),view,by_id,events)
