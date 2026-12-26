"""3.7 尾响边界只从已接受的纯扫弦推导，原始门控始终可重放。"""
from copy import deepcopy
from math import ceil
from harmony_v2_guitar import _digest
from instrumental_source_melody import fingerprint

US = 1000000
MAX_SHIFT_US = 15000
WINDOWS = ('allowed_onset_intervals','texture_onset_intervals')
VETO = ('rest_intervals','lead_opened_intervals','motif_intervals','motif_only_intervals','protected_intervals')
FIELDS = ('original_gate','effective_gate','effective_gate_digest','gate_adjustments','gate_adjustments_digest')


def _us(row,key,clock):
    seconds = row.get(key+'_seconds')
    return round((clock.seconds(row[key+'_tick']) if seconds is None else seconds)*US)


def _local(gate,name,sid):
    return (r for r in gate.get(name,()) if r.get('section_id',sid)==sid)


def grip_boundaries(chords,guitar):
    edges = [c['start_tick'] for c in guitar.get('configuration',{}).get('capo_segments',())]
    last = None
    for chord in chords:
        shape = (chord.get('grip_id'),chord.get('capo'),chord.get('frets'))
        if last!=shape:
            edges.append(chord['start_tick'])
        last = shape
    return sorted(set(edges))


def allowed(gate,sid,t):
    return (not any(r.get('motif_id') and r['start_tick']<=t<r['end_tick']
                    for r in gate.get('allowed_onset_intervals',()))
            and all(any(r['start_tick']<=t<r['end_tick'] for r in _local(gate,name,sid)) for name in WINDOWS)
            and not any(r['start_tick']<=t<r['end_tick'] for name in (*VETO,'ringout_intervals')
                        for r in gate.get(name,())))


def _blocked(gate,t,raw,clock,protected,boundaries):
    u = round(clock.seconds(t)*US)
    lo,hi = sorted((u,raw))
    return (any(r.get('motif_id') and _us(r,'start',clock)<=hi and lo<_us(r,'end',clock)
                for r in gate.get('allowed_onset_intervals',()))
            or any(_us(r,'start',clock)<=hi and lo<_us(r,'end',clock)
                for name in VETO for r in gate.get(name,()))
            or any(round(clock.seconds(a)*US)<=hi and lo<round(clock.seconds(z)*US) for a,z in protected)
            # 抢拍可以归到目标指型自己的起点。其余边界连同原始攻击端点都要检查。
            or any(x!=t and lo<=round(clock.seconds(x)*US)<=hi for x in boundaries))


def permit(gate,sid,t,raw,clock,protected,boundaries):
    """返回 False 拒绝，None 无需调整，或返回唯一相邻尾响的结束微秒。"""
    if 'terminal_start_us' in gate:
        from accompaniment_plan_v39 import within_recording
        if not within_recording(raw,gate.get('quiet_us', ()),gate['terminal_start_us']):
            return False
    if _blocked(gate,t,raw,clock,protected,boundaries):
        return False
    rows = [next((r for r in _local(gate,key,sid)
                  if _us(r,'start',clock)<=raw<_us(r,'end',clock)),None) for key in WINDOWS]
    if not all(rows):
        return False
    if allowed(gate,sid,t):
        if 'timeline_v38' in gate:
            from accompaniment_plan_v38 import allowed as permitted
            if not permitted(gate['timeline_v38'],t):
                return False
        return None
    u = round(clock.seconds(t)*US)
    if not 0<raw-u<=MAX_SHIFT_US:
        return False
    tails = [r for r in _local(gate,'ringout_intervals',sid)
             if _us(r,'start',clock)<=u<_us(r,'end',clock)<=raw and r['start_tick']<=t<r['end_tick']]
    if len(tails)!=1 or any(r is not tails[0] and _us(r,'start',clock)<=raw and u<_us(r,'end',clock)
                           for r in gate.get('ringout_intervals',())):
        return False
    if 'timeline_v38' in gate and tails[0]['end_tick'] not in gate.get('measured_ringout_ends_v38',()):
        return False
    end = _us(tails[0],'end',clock)
    if any(_us(r,'start',clock)!=end or r['start_tick']!=tails[0]['end_tick'] for r in rows):
        return False
    return end


def derive(original,actions,clock,protected=(),boundaries=()):
    gate,changes = deepcopy(original),[]
    for e in actions:
        if (e.get('pattern_id')!='INST_PURE_STRUM' or e.get('source_scope')!='instrumental'
                or e.get('realization_kind')!='transcribed_strum' or not e.get('evidence_refs')):
            raise ValueError('调整尾响必须绑定真实器乐纯扫弦')
        t,raw,sid = e['start_tick'],e['source_onset_us'],e['section_id']
        edge = permit(original,sid,t,raw,clock,protected,boundaries)
        if edge is False:
            raise ValueError('逐声扫弦跨越保护边界')
        if edge is not None:
            tail = next(r for r in _local(gate,'ringout_intervals',sid) if _us(r,'end',clock)==edge)
            tick = tail['end_tick']
            tail.update(end_tick=t,end_seconds=clock.seconds(t))
            gate['ringout_intervals'] = [r for r in gate['ringout_intervals'] if r['end_tick']>r['start_tick']]
            for name in WINDOWS:
                row = next(r for r in _local(gate,name,sid) if _us(r,'start',clock)==edge)
                row.update(start_tick=t,start_seconds=clock.seconds(t))
            if 'timeline_v38' in gate:
                timeline = gate['timeline_v38']
                for r in timeline:
                    if r['state']=='ringout' and r['end_tick']==tick:
                        r.update(end_tick=t,end_seconds=clock.seconds(t))
                    if r['state']=='active' and r['start_tick']==tick:
                        r.update(start_tick=t,start_seconds=clock.seconds(t))
                gate['timeline_v38'] = [r for r in timeline if r['start_tick']<r['end_tick']]
            changes.append(dict(section_id=sid,action_id=e['id'],start_tick=t,source_onset_us=raw,
                                original_end_tick=tick,original_end_us=edge,shift_us=raw-round(clock.seconds(t)*US),
                                evidence_refs=e['evidence_refs']))
        for s in e['strings']:
            at = t+4*abs(s-e['strings'][0])
            if not allowed(gate,sid,at) or _blocked(gate,t,round(clock.seconds(at)*US),clock,protected,boundaries):
                raise ValueError('逐弦展开后超出有效门控')
    if changes:
        gate['digest'] = fingerprint({k:v for k,v in gate.items() if k!='digest'})
    return dict(original_gate=original,effective_gate=gate,effective_gate_digest=_digest(gate),
                gate_adjustments=changes,gate_adjustments_digest=_digest(changes))


def validate(data, *, original_gate_digest=None):
    if (not all(k in data for k in FIELDS) or data['effective_gate_digest']!=_digest(data['effective_gate'])
            or data['gate_adjustments_digest']!=_digest(data['gate_adjustments'])
            or data.get('gate',data['effective_gate'])!=data['effective_gate']
            or original_gate_digest is not None and (not data['original_gate'] or
                                                     _digest(data['original_gate'])!=original_gate_digest)):
        raise ValueError('有效门控或调整记录与绑定不符')
    return data['effective_gate']


def reproject(gate,clock):
    """原秒边界重投影沿用入口门控的 3 毫秒吸附和向上取整规则。"""
    gate = deepcopy(gate)
    for k,rows in list(gate.items()):
        if not k.endswith('_intervals'):
            continue
        for r in rows:
            for key in ('start','end'):
                s = r[key+'_seconds']
                tick = clock.tick(s)
                grid = round(tick/120)*120
                r[key+'_tick'] = grid if abs(clock.seconds(grid)-s)<=.003 else ceil(tick-1e-7)
        gate[k] = [r for r in rows if r['start_tick']<r['end_tick']]
    gate['digest'] = fingerprint({k:v for k,v in gate.items() if k!='digest'})
    return gate
