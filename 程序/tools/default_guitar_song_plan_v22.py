"""先运行冻结的鼓组与木吉他规划，只有持续扫弦成立才启用局部规则。"""
from itertools import groupby

import default_guitar_song_plan as legacy
import default_guitar_song_plan_v21 as acoustic
import guitar_strum_continuity as continuity
from default_guitar_patterns import for_meter
from harmony_v2_guitar import _digest
from vocal_guitar_strum_evidence import metrics, PROJECTION

POLICY_VERSION = 'v2.2'
BRIDGE = dict(guitar_share=.55,r2=.75,r3=.35,ge3_per_4beat=2.5,chord_match=.70)
COLOR = dict(guitar_share=.85,r3=.55,ge3_per_4beat=5.,r2=.60)
RETURN = dict(guitar_share=.80,r2=.70,r3=.35,ge3_per_4beat=3.,chord_match=.70)
RULES = dict(bridge_fit=.65,color_fit=.70,return_fit=.70,color_match=.60,
             entry_bars=2,window=4,return_before=2,background_weight=.18,
             return_lift=1.,verse_lift=1.5,verse_progress=.35,pre_lift=3.,pre_score=.45)


def recognition_config_digest():
    return _digest([POLICY_VERSION,PROJECTION,acoustic.RULES,continuity.OPENING,continuity.RULES,
                    BRIDGE,COLOR,RETURN,RULES])


def _enough(m,limits):
    return all(m[k]>=limit for k,limit in limits.items())


def _rival(row):
    return (max(row['piano_share'],row['strings_share'])>=acoustic.RULES['rival_share']
            or row.get('independent_lead',False))


def _fit(r,profile):
    return continuity.match(r['slots'] or r['guitar_slots'],profile)


def _color(rows,aggregate):
    if aggregate['chord_match'] < RULES['color_match']:
        return None
    for i,r in enumerate(rows):
        if (not r['valid'] or r['strong_drums'] or _rival(r) or r['hit']
                or not _enough(r,COLOR) or acoustic._reject(r)!='low_chord_match'):
            continue
        for j in (i-1,i+1):
            if 0<=j<len(rows) and rows[j]['hit'] and rows[max(i,j)]['linked']:
                if _fit(r,rows[j]['slots'] or rows[j]['guitar_slots'])>=RULES['color_fit']:
                    return r['measure']
    return None


def _windows(bars,details,owners):
    part = []
    for b in bars:
        n = b['measure']
        r = details[n]
        if part and (not r['linked'] or len(part)>=RULES['window']
                     or owners.get(n)!=owners.get(part[-1]) or r['cadence'] or details[part[-1]]['cadence']):
            yield part
            part = []
        part.append(n)
    if part:
        yield part


def _confirm(parts,details,reference,prior,profile):
    """独立投票结束后才检查前后邻窗。桥接结果不参与第二次投票。"""
    decisions = []
    last_color = None
    for part in parts:
        rows = [details[n] for n in part]
        valid = [r for r in rows if r['valid']]
        m = metrics(valid)
        color = _color(rows,m)
        if color is not None:
            if last_color is not None and color-last_color < RULES['window']:
                color = None
            else:
                last_color = color
        hits = sum(r['hit'] and not r['strong_drums'] for r in valid)
        weak = (len(valid)>=2 and not acoustic._reject(m) and
                2*(hits+int(color is not None))>len(valid)
                and not any(_rival(r) for r in valid))
        reason = ('reference' if all(n in reference for n in part) else
                  'acoustic' if all(n in prior for n in part) else 'continuous' if weak else None)
        fit = sum(_fit(r,profile) for r in rows)/len(rows)
        decisions.append(dict(measures=part,reason=reason,metrics=m,color_vote=color,fit=round(fit,5)))
    independent = [bool(d['reason']) for d in decisions]
    for i,d in enumerate(decisions):
        if independent[i] or not i or i+1==len(parts) or not (independent[i-1] and independent[i+1]):
            continue
        rows = [details[n] for n in parts[i]]
        if (rows[0]['linked'] and details[parts[i+1][0]]['linked'] and len(rows)<=RULES['window']
                and all(r['valid'] and not r['cadence'] and not _rival(r) and not r.get('protected') for r in rows)
                and any(r['hit'] for r in rows) and _enough(d['metrics'],BRIDGE) and d['fit']>=RULES['bridge_fit']):
            d['reason'] = 'bridge'
    return decisions


def _reference_edge(i,numbers,details,reference):
    """只和直接相连的原鼓组小节比较。失真时吉他可能漏检或被标成别的乐器。"""
    row = details[numbers[i]]
    if row['cadence'] or not row['strong_drums'] or row['rms'] <= 0:
        return False
    for j in (i-1,i+1):
        if not 0 <= j < len(numbers) or numbers[j] not in reference:
            continue
        # linked 记录在相邻两节中较晚的一节。跌幅始终从原鼓组小节算向新边界。
        if not details[numbers[max(i,j)]]['linked']:
            continue
        anchor = details[numbers[j]]['rms']
        if anchor > 0:
            if legacy._db(anchor,row['rms']) < acoustic.RULES['boundary_db']:
                return True
        elif row['valid'] and row['hit']:
            # 邻节没有可比较的伴奏能量时，仍可凭清晰的吉他起音接扫。
            return True
    return False


def _entry(numbers,details,reference):
    entry = set()
    for i,n in enumerate(numbers):
        if n not in reference or not i or numbers[i-1] in reference:
            continue
        run = []
        for j in range(i-1,-1,-1):
            r = details[numbers[j]]
            if (not details[numbers[j+1]]['linked'] or numbers[j] in reference or r['cadence']
                    or r.get('protected') or not r['strong_drums'] or not r['hit']):
                break
            run.append(numbers[j])
        if len(run)>=RULES['entry_bars']:
            entry.update(run)
    return entry


def _return(numbers,details,reference,profile):
    """只向合格的退鼓窗口两端有限扩展，不重复使用扩展后的小节。"""
    if not reference:
        return set()
    tail = [n for n in numbers if n>max(reference)]
    def light(n):
        r = details[n]
        return (r['valid'] and not r['strong_drums'] and not r['cadence']
                and not _rival(r) and _fit(r,profile)>=RULES['return_fit'])
    result = set()
    for i in range(len(tail)):
        for length in range(RULES['window'],1,-1):
            group = tail[i:i+length]
            if len(group)!=length or not all(map(light,group)):
                continue
            rows = [details[n] for n in group]
            if (not all(r['linked'] for r in rows[1:]) or not _enough(metrics(rows),RETURN)
                    or not any(a['hit'] and b['hit'] for a,b in zip(rows,rows[1:]))):
                continue
            result.update(group)
            for j in range(i-1,max(-1,i-RULES['return_before']-1),-1):
                if not details[tail[j+1]]['linked'] or not light(tail[j]):
                    break
                result.add(tail[j])
            if i+length<len(tail):
                last = details[tail[i+length]]
                if last['cadence'] and not last['strong_drums']:
                    result.add(last['measure'])
            break
    return result


def _pattern(bars,details,confirmed,library,meter,bpm,previous):
    from default_guitar_realization import sweep_attacks
    scores = {}
    for pattern in library.values():
        if not pattern.strum or pattern.meter!=meter or not pattern.suitable(bpm):
            continue
        hits = total = 0.
        for b in bars:
            n = b['measure']
            r = details[n]
            if n not in confirmed or b['meter']!=meter or r['cadence']:
                continue
            expected = list(sweep_attacks(b,pattern))
            for heard,weight in ((r['onsets'],1. if r['hit'] else RULES['background_weight']),
                                 (r['heard'],RULES['background_weight'])):
                if heard:
                    hits += weight*acoustic._fit(expected,heard)
                    total += weight*(len(expected)+len(heard))
        scores[pattern.id] = round(2*hits/max(1,total),6)
    return min(scores,key=lambda k:(-scores[k],k not in previous,k)),scores


def _level(r,ref,reason):
    if reason=='entry':
        return 'mf'
    if reason in ('reference','reference_edge'):
        return 'f' if ref['energy_score']>=acoustic.RULES['forte_score'] else 'mf'
    if reason=='return' or r['cadence']:
        return 'mp' if ref['accompaniment_lift_db']>RULES['return_lift'] else 'p'
    if r['strong_drums']:
        return 'mf'
    if ref['form']=='pre_chorus':
        return 'mf' if ref['accompaniment_lift_db']>=RULES['pre_lift'] and ref['energy_score']>=RULES['pre_score'] else 'mp'
    return 'mp' if ref['accompaniment_lift_db']>=RULES['verse_lift'] or ref['progression']>=RULES['verse_progress'] else 'p'


def _extend(project,bars,library,plan,evidence,proof):
    timeline = project['shared_analysis'].get('sections',())
    details = continuity.observe(project,bars,evidence)
    numbers = list(details)
    old = {n:s for s in plan['sections'] for n in s['measures']}
    owners = {n:s['reference_window'] for n,s in old.items()}
    reference = set(proof['reference_strum'])
    prior = {n for n,s in old.items() if s['acoustic_strum']['triggered']}
    # 新拆出的区间不改变任何原始鼓组窗口及其基线。
    refs,_ = acoustic._references(list(legacy._phrases(plan['bar_assignments'])),
                                  project['shared_analysis'],project['accepted_vocal_project'])
    for b in bars:
        n = b['measure']
        r = details[n]
        r['protected'] = (not b['full'] or any(s['kind']!='vocal' and s['start_tick']<b['end_tick']
                         and b['start_tick']<s['end_tick'] for s in timeline))
        if n not in old:
            nearest = min(old,key=lambda k:(abs(n-k),k))
            owners[n] = owners[nearest]
    parts = list(_windows(bars,details,owners))
    decisions = _confirm(parts,details,reference,prior,proof['profile'])
    reasons = {n:d['reason'] for d in decisions for n in d['measures'] if d['reason']}
    reasons.update(dict.fromkeys(prior,'acoustic'))
    reasons.update(dict.fromkeys(reference,'reference'))
    # 新露出的零散区间只能跟随原鼓组窗中直接相连的一侧，不向资格分母补票。
    for i,n in enumerate(numbers):
        if (n not in old and refs[owners[n]-1]['strum_allowed']
                and _reference_edge(i,numbers,details,reference)):
            reasons[n] = 'reference_edge'
    reasons.update(dict.fromkeys(_entry(numbers,details,reference),'entry'))
    reasons.update(dict.fromkeys(_return(numbers,details,reference,proof['profile']),'return'))
    for i,n in enumerate(numbers):
        if details[n]['cadence'] and i and numbers[i-1] in reasons:
            reasons[n] = 'cadence'
    bpm,meter = plan['bpm'],plan['primary_meter']
    sweep,scores = _pattern(bars,details,reasons,library,meter,bpm,plan['main_patterns'])
    normal = next(p.id for p in library.values() if not p.strum and p.meter==meter and p.suitable(bpm,True))
    for b in bars:
        n = b['measure']
        reason = reasons.get(n)
        ref = refs[owners[n]-1]
        prev = old.get(n,{}).get('main_pattern',normal)
        key = sweep if reason else (normal if library[prev].strum else prev)
        b.update(main_pattern=key,pattern_id=for_meter(library[key],b['meter'],bpm,library).id,
                 dynamic=_level(details[n],ref,reason) if reason else ref['dynamic'],
                 local_grip_fallback=False,continuity_reason=reason,
                 cadence=bool(reason and details[n]['cadence']))
    sections,chosen = [],[]
    def identity(b):
        n = b['measure']
        return owners[n],b['main_pattern'],b['dynamic'],b['continuity_reason'],b['cadence']
    for (number,key,dynamic,reason,cadence),group in groupby(bars,key=identity):
        part = list(group)
        rows = [details[b['measure']] for b in part]
        ref = refs[number-1]
        acoustic_row = acoustic._acoustic(rows,plan['baseline']['accompaniment_rms'],True,
                                          full_bars=sum(b['full'] for b in part),connected=False)
        s = dict(ref,section=len(sections)+1,measures=[b['measure'] for b in part],
                 start_tick=part[0]['start_tick'],end_tick=part[-1]['end_tick'],main_pattern=key,
                 full_bars=sum(b['full'] for b in part),dynamic=dynamic,reference_window=number,
                 reference_strum=reason=='reference',reference_dynamic=ref['dynamic'],
                 reference_score=ref['energy_score'],strum_allowed=bool(reason),
                 continuity_reason=reason,cadence=cadence,acoustic_strum=acoustic_row)
        for b in part:
            b['section'] = s['section']
        sections.append(s)
        if not cadence:
            chosen.append(key)
    proof['decisions'] = decisions
    proof['split_observations_digest'] = _digest(list(details.values()))
    plan.update(rhythm_scores=scores,main_patterns=list(dict.fromkeys(chosen)),sections=sections,
                macro_switches=sum(a!=b for a,b in zip(chosen,chosen[1:])),bar_assignments=bars)


def plan_song(project,bars,library,digest,vocal_strum_evidence,*,split_windows=None):
    plan = acoustic.plan_song(project,bars,library,digest,vocal_strum_evidence)
    details = continuity.observe(project,bars,vocal_strum_evidence)
    proof = continuity.qualify(bars,details,plan['sections'],project['shared_analysis'].get('sections',()))
    proof['observations_digest'] = _digest(list(details.values()))
    if proof['qualified']:
        editable = split_windows() if split_windows else bars
        _extend(project,editable,library,plan,vocal_strum_evidence,proof)
    plan.update(policy_version=POLICY_VERSION,recognition_config_digest=recognition_config_digest(),
                continuity_evidence=proof,continuity_evidence_digest=_digest(proof))
    return plan
