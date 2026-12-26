"""先固定原四小节的鼓组判定，再按木吉他起音处理局部强边界。"""
from collections import Counter
from itertools import groupby
from statistics import median

import default_guitar_song_plan as legacy
from default_guitar_patterns import VERSION, for_meter
from harmony_v2_guitar import _digest
from vocal_guitar_strum_evidence import PROJECTION, metrics, project_bars, validate_evidence

POLICY_VERSION = 'v2.1'
RULES = dict(guitar_share=.50, rival_share=.40, ge3_per_4beat=3., r3=.35, r2=.60,
             chord_match=.60, tail_chord_match=.52, min_start_bars=2, max_tail_bars=2,
             lift_db=4.5, boundary_db=4., sustained_share=.75,
             strong_drum_rms=.05, strong_drum_ratio=.38, match_ticks=54, forte_score=.76,
             reference_bars=8, sustained_bars=4, drive_density=4., drive_r3=.60)


def recognition_config_digest():
    return _digest([POLICY_VERSION, PROJECTION, RULES])


def _reject(m, *, tail=False):
    if m['piano_share'] >= RULES['rival_share'] or m['strings_share'] >= RULES['rival_share']:
        return 'keyboard_or_strings'
    for key in ('guitar_share','r3','r2','ge3_per_4beat'):
        if m[key] < RULES[key]:
            return 'low_'+key
    if m['chord_match'] < RULES['tail_chord_match' if tail else 'chord_match']:
        return 'low_chord_match'
    return None


def _references(groups, shared, voice):
    # 复用 v2.0 原始基线和力度计算。只扩充上游柱式织体的名称，不回写 shared。
    analysis = dict(shared, measure_textures=[
        dict(t,kind='block') if t.get('kind')=='strum' else t for t in shared.get('measure_textures',())])
    refs = [legacy._features(group,analysis,voice) for group in groups]
    baseline = legacy._energy(refs) if refs else {}
    return refs, baseline


def _interlude(prev, curr, sections):
    # 检查可编辑区间的端点，覆盖只占交接小节一部分的器乐段。
    left, right = prev['ranges'][-1][1], curr['ranges'][0][0]
    return left < right and any(s['kind']!='vocal' and s['start_tick']<right and left<s['end_tick']
                                for s in sections)


def _split(group, details, sections):
    start = 0
    for i in range(1,len(group)):
        prev, curr = group[i-1], group[i]
        a, b = details[prev['measure']], details[curr['measure']]
        jump = (a['valid'] and b['valid'] and a['hit'] != b['hit']
                and abs(legacy._db(b['rms'],a['rms'])) >= RULES['boundary_db'])
        if _interlude(prev,curr,sections) or jump:
            yield group[start:i]
            start = i
    yield group[start:]


def _acoustic(rows, base, sustained, *, full_bars, connected):
    valid = [r for r in rows if r['valid']]
    # 分窗和全曲基准只用起扫线。相邻短尾的逐小节投票和整窗统计共用延续线。
    tail = connected and min(len(valid),full_bars) <= RULES['max_tail_bars']
    m = metrics(valid)
    # 同一小节需同时具备吉他证据和弱鼓条件，强鼓小节仍留在有效小节分母中。
    hits = sum(not r['strong_drums'] and not _reject(r,tail=tail) for r in valid)
    rms = median([r['rms'] for r in valid] or [0.])
    lift = legacy._db(rms,base)
    reason = _reject(m,tail=tail)
    if not valid:
        reason = 'no_coverage'
    elif not reason and not tail and len(valid)<RULES['min_start_bars']:
        reason = 'short_start'
    elif not reason and sum(r['strong_drums'] for r in valid)*2 >= len(valid):
        reason = 'strong_drums'
    elif not reason and hits*2 <= len(valid):
        reason = 'not_sustained'
    elif not reason and not sustained and lift < RULES['lift_db']:
        reason = 'low_lift'
    return dict(**m, triggered=not reason, continued=tail and not reason,
                reason=reason or ('sustained' if sustained else 'lift'),
                lift_db=lift, reference_rms=base, valid_bars=len(valid), hit_bars=hits, streams=dict(Counter(r['stream'] for r in valid)),
                **{k:sum(r[k] for r in valid) for k in ('ge3','guitar_clusters','piano_ge3','strings_ge3',
                                                        'event_count','mix_count','editable_ticks','covered_ticks')})


def _section(ref, number, part, rows, base, sustained, *, connected):
    full_bars = sum(b['full'] for b in part)
    acoustic = _acoustic(rows,base,sustained,full_bars=full_bars,connected=connected)
    section = dict(ref, reference_window=number, reference_strum=ref['strum_allowed'],
                   reference_dynamic=ref['dynamic'], reference_score=ref['energy_score'],
                   measures=[b['measure'] for b in part], full_bars=full_bars,
                   start_tick=part[0]['start_tick'], end_tick=part[-1]['end_tick'], acoustic_strum=acoustic)
    if acoustic['triggered'] and not ref['strum_allowed']:
        # 补足原公式 30% 的鼓组项，保留音高、密度与全曲位置的贡献。
        drive = min(1., .5*acoustic['ge3_per_4beat']/RULES['drive_density']
                    + .5*acoustic['r3']/RULES['drive_r3'])
        voice = max(0., min(1., ref['vocal_lift']/5 + .25*ref['density_lift']))
        score = (.30*min(1.,max(0.,acoustic['lift_db']/6)) + .30*drive
                 + .20*voice + .20*ref['progression'])
        acoustic['guitar_drive'] = round(drive,4)
        section.update(strum_allowed=True, energy='high', energy_score=round(score,4),
                       form='final_chorus' if ref['progression']>=.7 else 'chorus',
                       dynamic='f' if score>=RULES['forte_score'] else 'mf')
    return section


def _fit(expected, heard):
    # 两个有序序列逐个配对，每个观测只能支持一个模板动作。
    i = j = matches = 0
    while i < len(expected) and j < len(heard):
        delta = expected[i]-heard[j]
        if abs(delta) <= RULES['match_ticks']:
            matches += 1
            i += 1
            j += 1
        elif delta < 0:
            i += 1
        else:
            j += 1
    return matches


def _sweep(chosen, parts, sections, details, library, bpm):
    from default_guitar_realization import sweep_attacks
    active = [b for key,part,s in zip(chosen,parts,sections) if library[key].strum for b in part
              if b['meter']=='4/4' and details[b['measure']]['valid']
              and not _reject(details[b['measure']],tail=s['acoustic_strum']['continued'])]
    if not active:
        return None, {}
    scores = {}
    for p in library.values():
        if not p.strum or p.meter!='4/4' or not p.suitable(bpm):
            continue
        hits = total = 0
        for b in active:
            expected = list(sweep_attacks(b,p))
            heard = details[b['measure']]['onsets']
            hits += _fit(expected,heard)
            total += len(expected)+len(heard)
        scores[p.id] = round(2*hits/max(1,total),6)
    # 同分时先保留原力度规划的候选，再按库中固定的标识排序。
    return min(scores,key=lambda k:(-scores[k],k not in chosen,k)), scores


def _choose(refs, sections, parts, details, library, meter, bpm):
    # 通路 B 没有改变扫弦资格的参考窗只投一次票。保留原来的零完整小节窗口，
    # 它们仍影响 v2.0 的防抖与结尾约束。只有拆出的短片段才需要跟随相邻主型。
    windows, owners = [], []
    for number, group in groupby(sections, key=lambda s:s['reference_window']):
        children = list(group)
        ref = refs[number-1]
        if all(s['strum_allowed']==ref['strum_allowed'] for s in children):
            owners.extend([len(windows)]*len(children))
            windows.append(ref)
        else:
            for s in children:
                owners.append(len(windows))
                windows.append(s)
    indices = [i for i,s in enumerate(windows) if s['full_bars'] or 'reference_window' not in s]
    if not indices:
        indices = list(range(len(windows)))
    keys = legacy._choose([windows[i] for i in indices],meter,bpm,library)
    selected = dict(zip(indices,keys))
    for i,s in enumerate(windows):
        if i in selected:
            continue
        before = selected.get(i-1)
        after = next((selected[j] for j in indices if j>i), None)
        neighbors = [k for k in (before,after) if k]
        selected[i] = next((k for k in neighbors if library[k].strum==s['strum_allowed']), neighbors[0])
    chosen = [selected[i] for i in owners]
    scores = {}
    if meter=='4/4' and any(library[k].strum for k in chosen):
        sweep, scores = _sweep(chosen,parts,sections,details,library,bpm)
        short = sum(s['full_bars'] for s in sections)<64
        quiet = any(s['energy']=='low' and s['full_bars'] for s in sections)
        for i,k in enumerate(chosen):
            if library[k].strum:
                chosen[i] = sweep or k
            elif short and quiet and k=='D_ARP_4_4_PINCH_8':
                chosen[i] = 'D_ARP_4_4_53231323'
    return chosen, scores


def plan_song(project, bars, library, digest, vocal_strum_evidence):
    shared, voice = project['shared_analysis'], project['accepted_vocal_project']
    validate_evidence(vocal_strum_evidence,shared)
    timing = voice['timing']
    bpm = round(timing.get('steady_tempo_bpm') or timing.get('unrounded_tempo_bpm') or 90,3)
    meter = Counter(b['meter'] for b in bars).most_common(1)[0][0] if bars else None
    groups = list(legacy._phrases(bars))
    refs, baseline = _references(groups,shared,voice)
    stats = project_bars(project,bars,vocal_strum_evidence)
    for b,r in zip(bars,stats):
        f = legacy._features([b],shared,voice)
        r.update(rms=f['accompaniment_rms'], hit=r['valid'] and not _reject(r),
                 strong_drums=f['drum_ratio']>=RULES['strong_drum_ratio']
                              and f['drum_rms']>=RULES['strong_drum_rms'])
    details = {r['measure']:r for r in stats}
    valid = [r for r in stats if r['valid']]
    sustained = (len(valid)>=RULES['sustained_bars'] and valid[0]['hit']
                 and sum(r['hit'] for r in valid)>=RULES['sustained_share']*len(valid))
    base = baseline.get('accompaniment_rms',0.)
    reference_bars = RULES['reference_bars']
    if not sustained and any(r['hit'] for r in valid[:reference_bars]):
        # 开头的参考窗可能已含高潮。只给通路 B 另取前八个有声非扫弦小节作基准。
        quiet = [r['rms'] for r in valid if not r['hit'] and r['rms']>0]
        if quiet:
            base = median(quiet[:reference_bars])
    sections, parts = [], []
    timeline = shared.get('sections',())
    prev_strum = None
    for number,(group,ref) in enumerate(zip(groups,refs),1):
        for part in _split(group,details,timeline):
            rows = [details[b['measure']] for b in part]
            # 只继承紧邻的通路 B 触发。比较交界两小节，能量上升不截断扫弦。
            connected = (prev_strum is not None and prev_strum['end_tick']==part[0]['start_tick']
                         and not _interlude(prev_strum,part[0],timeline)
                         and legacy._db(details[prev_strum['measure']]['rms'],rows[0]['rms']) < RULES['boundary_db'])
            section = _section(ref,number,part,rows,base,sustained,connected=connected)
            prev_strum = part[-1] if section['acoustic_strum']['triggered'] else None
            sections.append(section)
            parts.append(part)
    chosen, scores = _choose(refs,sections,parts,details,library,meter,bpm) if sections else ([],{})
    for i,(s,key,part) in enumerate(zip(sections,chosen,parts),1):
        s.update(section=i,main_pattern=key)
        for b in part:
            local = for_meter(library[key],b['meter'],bpm,library)
            b.update(section=i, main_pattern=key, pattern_id=local.id, dynamic=s['dynamic'],
                     local_grip_fallback=False)
    return dict(version=VERSION, policy_version=POLICY_VERSION, config_digest=digest, bpm=bpm,
                strum_evidence_digest=vocal_strum_evidence['digest'],
                recognition_config_digest=recognition_config_digest(), rhythm_scores=scores,
                primary_meter=meter, baseline=baseline, main_patterns=list(dict.fromkeys(chosen)),
                macro_switches=sum(a!=b for a,b in zip(chosen,chosen[1:])), sections=sections,
                bar_assignments=bars, strum_bar_count=0, arpeggio_bar_count=0, pinch_bar_count=0,
                local_fallback_bars=[], supplemental_fingers={})
