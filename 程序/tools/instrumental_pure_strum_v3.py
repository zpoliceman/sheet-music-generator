"""器乐纯扫弦 v3。保护声部分解结果，按全曲观测逐声落谱并独立验收。"""
from copy import deepcopy

from accompaniment_arrange import TUNING
from default_guitar_patterns import meter_name
from guitar_pattern_performance import performance_notes
from harmony_v2_guitar import _digest
from instrumental_entry_gate import instrument_sections
from instrumental_pure_strum import PATTERN, LEAD_FIELDS, classify, lead_inventory, _grip, _chord_tones
from instrumental_pure_strum_v2 import _protection, _rhythm, LIGHT, RELAXED
import strum_effective_gate as gates
import strum_transcription_solver as solver
import strum_interlude_v37 as interlude
from strum_transcription_evidence import config_digest

VERSION = 3
MIN_COVERAGE = .8
SLOW = dict(original_window_us=48000,min_collapse=.25,min_triple_gain=.20,min_sweep_share=.60)


def previous_config_digest():
    return _digest([VERSION,MIN_COVERAGE,LIGHT,RELAXED,SLOW,solver.RULES,config_digest(),gates.MAX_SHIFT_US])


def pure_strum_config_digest():
    return _digest([previous_config_digest(),interlude.RULES])


def bound_config(digest):
    if digest not in (previous_config_digest(),pure_strum_config_digest()):
        raise ValueError('未知的器乐纯扫弦 v3 配置')
    return digest


def _cluster_view(ir,sid,clock,*,extended=None):
    """仅供分类统计的视图。慢扫中的各音共用簇首，原声部保留每个音的真实到达时间。"""
    names = ('lead_voice','inner_voices')
    view = dict(ir)
    for name in names:
        view[name] = [dict(n) for n in ir.get(name,()) if n['section_id']==sid]
    notes = sorted((n for name in names for n in view[name]
                    if not n.get('percussive_artifact') and not n.get('is_drum')),key=lambda n:n['start_seconds'])
    rows = [dict(start_us=round(n['start_seconds']*1000000),pitch=n['pitch_midi'],
                 family=n.get('family'),program=n.get('program',-1)) for n in notes]
    for group in solver.clusters(rows,clock):
        if extended is not None and group[-1][1]['start_us']-group[0][1]['start_us']>SLOW['original_window_us']:
            extended.append([n for _,n in group])
        first = notes[group[0][0]]['start_seconds']
        for i,_ in group:
            notes[i]['start_seconds'] = first
    return view


def _passes_light(row):
    metrics = dict(row['metrics'],active_measures=row['active_measures'],active_block_share=row['active_block_share'])
    return (all(metrics[k]>=v for k,v in LIGHT.items()) and metrics['step_rate']<=.2
            and metrics['lead_step_rate']<.3 and len(row['repeating_measures'])>=4)


def _slow_recovery(original,revised,extended,chords,bars,clock,*,precise=False):
    """原始双音率不足时，只让有连续、同向和弦起音的显著慢扫重新取得资格。"""
    old,new = original['metrics'],revised['metrics']
    collapse = 1-new['cluster_count']/max(1,old['cluster_count'])
    gain = new['share_ge3']-old['share_ge3']
    proof = dict(original_clusters=old['cluster_count'],merged_clusters=new['cluster_count'],
                 original_share_ge2=old['share_ge2'],triple_gain=gain,ordered_slots=[])
    original['slow_strum_check'] = proof
    if collapse<SLOW['min_collapse'] or gain<SLOW['min_triple_gain']:
        return False
    if any(m['guitar_share']<LIGHT['guitar_share'] or m['chord_match']<LIGHT['chord_match']
           or m['step_rate']>.2 or m['lead_step_rate']>=.3 for m in (old,new)):
        return False
    # 使用合并前的音高和微秒。横跨旧 48 毫秒窗的三个和弦音要依次到达，
    # 同时出现的双音加一根晚到的弦不能冒充慢扫。每格至多记一次。
    ordered = set()
    for group in extended:
        t = round(clock.tick(group[0]['start_us']/solver.US)/solver.GRID)*solver.GRID
        chord = next((c for c in chords if c['start_tick']<=t<c['end_tick']),None)
        tones = _chord_tones(chord)
        first = {}
        for n in group:
            if n['pitch']%12 in tones:
                first.setdefault(n['pitch'],n['start_us'])
        vote,count,span = solver.arrival_order(((us,p,1.) for p,us in first.items()),precise=precise)
        if count>=3 and span>SLOW['original_window_us'] and abs(vote)>=solver.RULES['clear_order']:
            ordered.add(t)
    proof['ordered_slots'] = sorted(ordered)
    if len(ordered)<new['cluster_count']*SLOW['min_sweep_share']:
        return False
    measures = sum(b['start_tick']<original['end_tick'] and original['start_tick']<b['end_tick'] for b in bars)
    # 短段没有四节可比较，要求每一簇都是可核对的有序慢扫，且合并后通过常规分类。
    if measures<LIGHT['active_measures']:
        return not revised['reasons'] and len(ordered)==new['cluster_count']
    return _passes_light(revised)


def _classify(s,ir,g,shared,chords,bars,clock,manual,fixed,gate,protected,leads,*,previous=False):
    final,clusters = classify(s,ir,shared.get('measure_textures',()),chords,bars,clock)
    frozen = ir.get('strum_before_recovery',{}).get(s['section_id'])
    row = deepcopy(frozen['row']) if frozen else final
    veto = set(_protection(s,ir,g,manual,fixed))
    if final['metrics']['stereo_separated'] or row['metrics']['stereo_separated']:
        veto.add('independent_lead')
    # _protection 已核对救回的主奏、动机和独立声部。普通重开窗只禁止窗内扫弦，
    # 由 _realize 逐声检查门控，不影响窗外攻击的分类。
    reasons = set(row['reasons'])
    if not previous and not veto and reasons and reasons<=interlude.RECHECK:
        proof = interlude.short_strum(s,ir,row,final,chords,bars,clock)
        if proof:
            row['short_strum_evidence'] = proof
            reasons.clear()
    if not veto and reasons and reasons<=set(RELAXED)|{'few_pairs'}:
        extended = []
        grouped = _cluster_view(ir,s['section_id'],clock,extended=extended)
        revised,groups = classify(s,grouped,shared.get('measure_textures',()),chords,bars,clock)
        if revised['metrics']['share_ge3']>row['metrics']['share_ge3'] and not set(revised['reasons']).difference(RELAXED):
            if 'few_pairs' in reasons:
                _rhythm(revised,groups,shared.get('measure_textures',()),gate,bars,clock,protected)
                if _slow_recovery(row,revised,extended,chords,bars,clock,precise='terminal_start_us' in gate):
                    revised['slow_strum_check'] = row['slow_strum_check']
                    row = revised
                    reasons.clear()
            else:
                row,clusters,frozen = revised,groups,None
                reasons = set(row['reasons'])
    if reasons and not reasons.difference(RELAXED) and not veto:
        _rhythm(row,frozen['clusters'] if frozen else clusters,shared.get('measure_textures',()),
                gate,bars,clock,protected)
        if _passes_light(row):
            reasons.clear()
    row.update(reasons=sorted(reasons|veto),is_pure_strum=False,strum_count=0)
    return row


def _realize(row,shared,g,bars,clock,chords,slots,gate,protected,boundaries):
    sid = row['section_id']
    windows = []
    for bar in bars:
        a,z = max(row['start_tick'],bar['start_tick']),min(row['end_tick'],bar['end_tick'])
        if z<=a:
            continue
        segments = [(max(a,e['start_tick']),min(z,e['end_tick']),e) for e in chords
                    if e['start_tick']<z and a<e['end_tick'] and e.get('frets') and e.get('grip_id')]
        b = dict(bar,measure=bar['number'],meter=meter_name(bar['meter']))
        windows.append((solver.context(b,shared),segments))
    stops = [a for a,z in protected]+[r['start_tick'] for k in gates.VETO for r in gate.get(k,())]+boundaries
    def limit(c):
        t = c['tick']
        if (not _grip(c['chord'],t,g) or
                gates.permit(gate,sid,t,c['source'],clock,protected,boundaries) is False):
            return t
        return min((x for x in stops if x>t),default=c['stop'])
    actions,notes,candidates = solver.solve(windows,slots,clock,section=row,limits=limit,
                                            precise='terminal_start_us' in gate)
    # 主奏专用窗内的起音和休止一样，不要求由伴奏解释，也不能用来凑解释率。
    reserved = [r for name in gates.VETO for r in gate.get(name,()) if r.get('section_id',sid)==sid]
    trusted = {c['tick'] for c in candidates if c['tier']!='local' and not any(
        a<=c['tick']<z for a,z in protected) and not any(
        r['start_tick']<=c['tick']<r['end_tick'] for r in reserved)}
    explained = trusted.intersection(e['start_tick'] for e in actions)
    coverage = len(explained)/max(1,len(trusted))
    row.update(trusted_attacks=sorted(trusted),explained_attacks=sorted(explained),coverage=coverage)
    if not actions or coverage<MIN_COVERAGE:
        row.update(reasons=['coverage'])
        return [],[]
    try:
        gates.derive(gate,actions,clock,protected,boundaries)
    except ValueError:
        row.update(reasons=['expanded_gate'])
        return [],[]
    row.update(is_pure_strum=True,strum_count=len(actions))
    return actions,notes


def plan(shared,ir,gate,guitar,bars,clock,chords,protected,manual,leads,fixed,*,strum_evidence,
         policy_config=None,transitions=None,extension=None):
    config = pure_strum_config_digest() if policy_config is None else bound_config(policy_config)
    version = VERSION
    if extension:
        version,config = extension.VERSION,extension.pure_strum_config_digest()
    previous = config==previous_config_digest()
    bound = {(s['start_tick'],s['end_tick']):s for s in ir.get('sections',())}
    sections = []
    for s in instrument_sections(shared,clock):
        info = bound.get((s['start_tick'],s['end_tick']),{})
        key = info.get('section_id',s['section_id'])
        status = info.get('section_status',ir.get('section_status',{}).get(key,'no_evidence'))
        sections.append(dict(s,section_id=key,section_status=status))
    inventory = lead_inventory(leads,fixed,sections)
    diagnostics,accepted,actions,notes = [],[],[],[]
    slots = solver.project(strum_evidence,clock,shared.get('measure_textures',()),gate.get('texture_attacks',()),
                           gate=gate if 'terminal_start_us' in gate else None)
    boundaries = gates.grip_boundaries(chords,guitar)
    for s in sections:
        row = _classify(s,ir,guitar,shared,chords,bars,clock,manual,fixed,gate,protected,leads,previous=previous)
        local_protected = protected
        if extension:
            local_protected = extension.refine(row,s,ir,guitar,clock,leads,protected,inventory,gate,
                                               slots=slots,bars=bars,chords=chords,shared=shared)
        diagnostics.append(row)
        if row['reasons']:
            continue
        proposal = (transitions.propose(s,bars,clock,chords,slots,gate)
                    if transitions is not None and not previous and not row.get('fill_ids') else None)
        trial = proposal['blocked'] if proposal else local_protected
        gestures,played = _realize(row,shared,guitar,bars,clock,chords,slots,gate,trial,boundaries)
        if gestures:
            if row.get('fill_ids'):
                for n in inventory:
                    if n['id'] in row['fill_ids']:
                        n.update(frozen=True,local_fill=True)
                protected = trial
            if proposal:
                transitions.confirm(proposal,gestures[0],gate)
                protected = trial
                if extension:
                    protected = sorted([*trial,*[tuple(w) for prev in accepted for w in prev.get('fill_windows',())]])
                for n in inventory:
                    if n['id'] in proposal['removed']:
                        n.update(frozen=False,transition_source=True)
            replaced = [dict(n,reason='replaced_by_pure_strum') for n in inventory
                        if n['section_id']==s['section_id'] and not n['frozen']]
            accepted.append(dict(row,replaced_by_pure_strum=replaced))
            actions.extend(gestures)
            notes.extend(played)
    derived = gates.derive(gate,actions,clock,protected,boundaries)
    audit = dict(pure_strum_policy_version=version,pure_strum_config_digest=config,
                 pre_classification_leads=inventory,pure_strum_sections=accepted,
                 pure_strum_diagnostics=diagnostics,pure_strum_protected=[list(span) for span in protected],
                 transcription_digest=strum_evidence['digest'],**derived)
    return audit,actions,notes


def verify(guitar,report,by_id,events,*,extension=None):
    summary = guitar['instrumental_arrangement_v2']
    evidence = report['replay']['evidence']
    gate = gates.validate(evidence)
    version = extension.VERSION if extension else VERSION
    config = (extension.bound_config if extension else bound_config)(evidence.get('pure_strum_config_digest'))
    if (any(obj.get('pure_strum_policy_version')!=version
            or obj.get('pure_strum_config_digest')!=config
            or obj.get('effective_gate_digest')!=evidence['effective_gate_digest']
            or obj.get('gate_adjustments_digest')!=evidence['gate_adjustments_digest']
            for obj in (report,summary,evidence)) or report['digest']!=summary['digest']
            or any(report[k]!=evidence[k] for k in gates.FIELDS)
            or report['digest']!=_digest({k:v for k,v in report.items() if k not in ('digest','replay')})):
        raise ValueError('纯扫弦 v3 配置、门控或报告摘要不符')
    inventory = report['pre_classification_leads']
    sections = report['pure_strum_sections']
    interlude.verify_transitions(guitar,report,by_id,events)
    if (sections!=guitar['pure_strum_sections'] or
            [{k:v for k,v in s.items() if k!='replaced_by_pure_strum'} for s in sections]!=
            [s for s in report['pure_strum_diagnostics'] if s['is_pure_strum']]):
        raise ValueError('纯扫弦分类清单不符')
    actions = [e for e in guitar['default_pattern_actions'] if e.get('pattern_id')==PATTERN]
    replaced = set()
    for s in sections:
        sid = s['section_id']
        expected = [dict(n,reason='replaced_by_pure_strum') for n in inventory if n['section_id']==sid and not n['frozen']]
        local = [e for e in actions if e['section_id']==sid]
        covered = sorted(set(s['trusted_attacks']).intersection(e['start_tick'] for e in local))
        if (expected!=s['replaced_by_pure_strum'] or s['reasons'] or not local or len(local)!=s['strum_count']
                or any(n['id'] in by_id or not s['start_tick']<=n['start_tick']<s['end_tick'] for n in expected)
                or covered!=s['explained_attacks'] or s['coverage']!=len(covered)/max(1,len(s['trusted_attacks']))
                or s['coverage']<MIN_COVERAGE):
            raise ValueError('原主奏替换或可信攻击解释率不符')
        replaced.update(n['id'] for n in expected)
    for n in inventory:
        if n['id'] in replaced:
            continue
        current = by_id.get(n['id'])
        if (not current or any(current.get(k)!=n[k] for k in LEAD_FIELDS)
                or current.get('source_melody_id',current['id'])!=n['source_id']):
            raise ValueError('未替换主奏或重音改变')
    ids = [nid for e in actions for nid in e['note_ids']]
    if (len(ids)!=len(set(ids)) or set(ids)!={k for k,n in by_id.items() if n.get('source')=='instrumental_pure_strum'}
            or len(actions)!=sum(s['strum_count'] for s in sections)):
        raise ValueError('器乐纯扫弦动作与音符清单不符')
    played = {n['id']:n for n in performance_notes(guitar)}
    last = -1
    for e in actions:
        t,strings = e['start_tick'],e['strings']
        end = t+e['action_span_ticks']
        sid = e['section_id']
        s = next((s for s in sections if s['section_id']==sid),None)
        chart = next((d for d in guitar.get('fingering_diagrams',()) if d.get('chord_id')==e['chord_id']
                      and d['start_tick']<=t<end<=d['end_tick']),None)
        if (not chart or not s or not s['start_tick']<=t<end<=s['end_tick'] or t<last or t%120
                or end-t<120 or e['kind']!='strum' or e['source_scope']!='instrumental'
                or e['source']!='instrumental_pure_strum' or not e['evidence_refs']
                or type(e['source_onset_us']) is not int or e['token']!=('DA' if e['direction']=='down' else 'UH')
                or not any(all(a.get(k)==v for k,v in e.items()) and a.get('stroke')==e['direction']
                           for a in events[t])):
            raise ValueError(f'器乐扫弦动作、可见指型或起音不符 {t}')
        last = end
        frets = {int(s):f for s,f in chart['frets'].items()}
        if not _grip(chart,t,guitar):
            raise ValueError('可见指型与实际变调夹或已确认指型不符')
        order = sorted((s for s,f in frets.items() if f>=0),reverse=e['direction']=='down')
        if (strings!=order[:len(strings)] or e['direction']=='up' and len(strings)>3
                or any(frets.get(s,0)>=0 for s in set(range(min(strings),max(strings)+1))-set(strings))):
            raise ValueError('扫弦弦组不连续或与可见指型不符')
        for nid,string in zip(e['note_ids'],strings,strict=True):
            n,p = by_id[nid],played[nid]
            offset = 4*abs(string-strings[0])
            z = n['end_tick']
            if (n['start_tick']!=t or z-t<120 or z<end or z>chart['end_tick'] or n['fret']!=frets[string]
                    or n['pitch_midi']!=TUNING[string]+frets[string]+chart['capo']
                    or n['chord_id']!=e['chord_id'] or p['start_tick']!=t+offset or p['end_tick']-t-offset<120-offset
                    or not gates.allowed(gate,sid,t+offset)
                    or any(t<b and a<z for a,b in report['pure_strum_protected'])
                    or any(t<r['end_tick'] and r['start_tick']<z for r in gate['rest_intervals'])
                    or any(t<c['start_tick']<z for c in guitar['configuration'].get('capo_segments',()))):
                raise ValueError(f'逐弦逻辑或实响越界 {nid}')
    ids = set(ids)
    previous = {}
    for n in sorted(by_id.values(),key=lambda n:n['start_tick']):
        old = previous.get(n['string'])
        if old and old['end_tick']>n['start_tick'] and (old['id'] in ids or n['id'] in ids):
            raise ValueError('纯扫弦同弦重叠')
        if not old or n['end_tick']>old['end_tick']:
            previous[n['string']] = n
