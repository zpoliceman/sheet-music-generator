"""短气口延续和独立填句避让。逐声、逐弦、交接试算和重放沿用 v3。"""
import sys
from statistics import median

from harmony_v2_guitar import _digest
import instrumental_pure_strum_v3 as v3

VERSION = 4
PATTERN = v3.PATTERN
RULES = dict(max_bars=3,min_pairs=.55,min_match=.68,min_share=.52,max_fill=.55,pad_share=.22,min_energy_ratio=.33)


def pure_strum_config_digest():
    return _digest([VERSION,RULES,v3.pure_strum_config_digest()])


def bound_config(digest):
    if digest!=pure_strum_config_digest():
        raise ValueError('未知的第 4 版纯扫弦配置')
    return digest


def _pad_evidence(a,z,slots,bars,chords,shared,ir,sid,clock,*,precise=False):
    from instrumental_pure_strum import _chord_tones
    from instrumental_fingerstyle_v2 import containing
    from accompaniment_policy import ordered_total
    total = ordered_total if precise else sum
    duration = total(max(0,min(z,b['end_tick'])-max(a,b['start_tick']))/
                     (b['end_tick']-b['start_tick']) for b in bars)
    if not 0<duration<=2:
        return None
    # 只计其他乐器轨的有效瞬态。同格鼓声不能单独给扫弦投票。
    def peak(t):
        return max((p for _,p in slots[t]['peaks'] if p['drum_ratio']<2 and p['prominence']>=1
                    and p['strength']>=1.5 and (p['reexcitation']>=1 or p['decay']>=.9)),
                   key=lambda p:p['raw_flux'],default=None)
    hits = [(t,p) for t in sorted(slots) if a-1920<=t<z+1920 and (p:=peak(t))]
    local = [(t,p) for t,p in hits if a<=t<z]
    if len(local)<2:
        return None
    windows = shared.get('harmony_windows',())
    def level(x,y):
        values = [w['accompaniment_rms'] for w in windows if x<=w['start_tick']<y and
                  w.get('accompaniment_rms') is not None]
        return median(values) if values else None
    levels = [level(a-1920,a),level(a,z),level(z,z+1920)]
    if None in levels:
        levels = [median([p['raw_energy'] for t,p in hits if x<=t<y] or [0.])
                  for x,y in ((a-1920,a),(a,z),(z,z+1920))]
    if not levels[1] or not max(levels[0],levels[2]) or levels[1]<RULES['min_energy_ratio']*max(levels[0],levels[2]):
        return None
    guitar = [r for k in ('lead_voice','inner_voices') for r in ir.get(k,())
              if r['section_id']==sid and r.get('family')=='guitar']
    aligned = []
    for t,p in local:
        tones = _chord_tones(containing(chords,t))
        if any(r['pitch_midi']%12 in tones and abs(clock.tick(r['start_seconds'])-t)<=72 for r in guitar):
            aligned.append(t)
    if len(aligned)<2:
        return None
    return dict(peak_ticks=aligned,energy=levels,duration_bars=round(duration,4))


def refine(row,section,ir,guitar,clock,leads,protected,inventory,gate,*,slots=None,bars=(),chords=(),shared=None):
    """沿用原有同簇共振规则。低吉他占比的短气口还须有两侧延续和本段重击依据。"""
    a,z = section['start_tick'],section['end_tick']
    sid = section['section_id']
    m = row['metrics']
    if any(p['section_id']==sid for p in gate.get('foreground_phrases',())):
        row.update(reasons=sorted(set(row['reasons'])|{'independent_foreground'}),is_pure_strum=False)
        return protected
    if (section['kind']!='interlude' or not row['reasons'] or m['measure_count']>RULES['max_bars']
            or set(row['reasons']) & {'manual','no_evidence','no_pitched_events'}
            or m['guitar_share']<RULES['pad_share'] or m['chord_clusters']<2):
        return protected
    assigned = guitar.get('default_right_hand_plan',{}).get('bar_assignments',())
    left = max((b for b in assigned if b['ranges'][-1][1]<=a),key=lambda b:b['ranges'][-1][1],default=None)
    right = min((b for b in assigned if b['ranges'][0][0]>=z),key=lambda b:b['ranges'][0][0],default=None)
    if (not left or not right or a-left['ranges'][-1][1]>960 or right['ranges'][0][0]-z>960
            or any(b.get('realization_kind')!='transcribed_strum' or b.get('confirmed_stop') for b in (left,right))):
        return protected
    x,y = left['ranges'][-1][1],right['ranges'][0][0]
    if any(r['start_tick']<y and x<r['end_tick'] for r in gate.get('rest_intervals',())) or any(
            min(y,r['end_tick'])-max(x,r['start_tick'])>=240 for r in gate.get('ringout_intervals',())):
        return protected
    thick = m['guitar_share']<RULES['min_share']
    if thick:
        proof = _pad_evidence(a,z,slots or {},bars,chords,shared or {},ir,sid,clock,
                              precise='terminal_start_us' in gate)
        if not proof or m['chord_match']<.5:
            return protected
        row['pad_evidence'] = proof
    elif m['share_ge2']<RULES['min_pairs'] or m['chord_match']<RULES['min_match']:
        return protected
    sources = {n['event_id']:n for n in ir.get('lead_voice',[]) if n['section_id']==sid}
    strings = [r for r in ir.get('inner_voices',[]) if r['section_id']==sid and r.get('family')=='guitar']
    from instrumental_pure_strum import _chord_tones
    from instrumental_fingerstyle_v2 import containing
    local_inner = [r for r in ir.get('inner_voices',()) if r['section_id']==sid]
    def independent(n):
        if n.get('motif_id') or n.get('rescue_verified') or n.get('recovered_by'):
            return True
        simultaneous = 'start_seconds' in n and any(abs(n['start_seconds']-r['start_seconds'])<=.048 for r in strings)
        if thick and n.get('family') in ('piano','strings_ensemble','organ','synth_pad'):
            sec = n['start_seconds']
            tones = _chord_tones(containing(chords,clock.tick(sec)))
            # 声像分开时仍逐音辨认同步的和弦垫音，单独的起音、级进及色彩音优先留给填句。
            stack = sum(abs(r['start_seconds']-sec)<=.05 for r in local_inner)
            near = any(abs(r['start_seconds']-sec)<=.1 for r in strings)
            repeated = sum(r['pitch_midi']==n['pitch_midi'] for r in sources.values())>=2
            if (n['pitch_midi']%12 in tones and m['lead_step_rate']<=.3
                    and (stack>=2 and (near or repeated) or near and stack and not repeated)):
                return False
        return n.get('family')!='guitar' or not simultaneous
    fills = {k for k,n in sources.items() if independent(n)}
    pitches = {n['pitch_midi'] for n in sources.values()}
    if len(pitches)==2 and max(pitches)-min(pitches)<=2 and not fills:
        return protected
    if not fills:
        foreign = [r for r in ir.get('inner_voices',()) if r['section_id']==sid and r.get('family')!='guitar']
        pad = foreign and all(r.get('family') in ('strings_ensemble','organ','synth_pad')
                              and r['end_seconds']-r['start_seconds']>=.45 for r in foreign)
        if (m['stereo_separated'] and not thick or m['lead_step_rate']>.3 or
                'non_guitar' in row['reasons'] and not (pad or thick)):
            return protected
    local = [n for n in leads if n.get('polyphonic_event_id') in fills]
    if (len(local)!=len(fills) or sum(n['end_tick']-n['start_tick'] for n in local)>(z-a)*RULES['max_fill']):
        return protected
    local.sort(key=lambda n:n['start_tick'])
    windows = [(n['start_tick'],n['end_tick']) for n in local]
    row.update(reasons=[],continuation='local_fill' if local else 'continuous',
               fill_ids=[n['id'] for n in local],fill_refs=sorted(fills),fill_windows=[list(w) for w in windows])
    return sorted([*protected,*windows])


def plan(*args,policy_config=None,**kwargs):
    if policy_config is not None:
        bound_config(policy_config)
    return v3.plan(*args,extension=sys.modules[__name__],**kwargs)


def verify(guitar,report,by_id,events):
    v3.verify(guitar,report,by_id,events,extension=sys.modules[__name__])
    for s in report['pure_strum_sections']:
        if sorted(by_id[i]['polyphonic_event_id'] for i in s.get('fill_ids',()))!=s.get('fill_refs',[]):
            raise ValueError('独立填句的主奏证据不符')
        for ident,window in zip(s.get('fill_ids',()),s.get('fill_windows',()),strict=True):
            n = by_id[ident]
            if window!=[n['start_tick'],n['end_tick']] or window not in report['pure_strum_protected']:
                raise ValueError('独立填句与保留范围不符')
