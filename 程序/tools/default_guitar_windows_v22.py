"""先确定整次拨弦的保留范围，再从演唱和弦窗中扣除全部发声区间。"""
from collections import defaultdict
from itertools import chain

from default_guitar_patterns import METERS, meter_name
from guitar_complete_grip_motion import PROTECTED
from guitar_section_patterns import ordinary
from harmony_v2_playability import protected_indices
from listening_reviews import for_recording


def _regions(project):
    g = project['arrangements']['guitar']
    shared = project['shared_analysis']
    reviews = g.get('applied_picking_reviews',())
    if reviews:
        for r in for_recording(shared.get('input_binding',{})).get('picking_reviews',()):
            if r['key'] in reviews:
                yield r['start_tick'],r['end_tick']
    for r in g.get('notation_regions',()):
        if r.get('reason')=='explicit_selection':
            yield r['start_tick'],r['end_tick']
    for e in g.get('selected_pattern_actions',()):
        yield e['start_tick'],e['start_tick']+e['action_span_ticks']
    for s in shared.get('sections',()):
        if s['kind']!='vocal':
            yield s['start_tick'],s['end_tick']


def _spans(project):
    sections = project['shared_analysis'].get('sections',())
    guitar = project['arrangements']['guitar']
    capos = [r['start_tick'] for r in guitar.get('configuration',{}).get('capo_segments',())]
    for i,b in enumerate(project['harmony_v2']['measures'],1):
        if meter_name(b.get('meter',(4,4))) not in METERS:
            continue
        start = b['start_tick']
        for e in b.get('events',()):
            if not e.get('frets') or e.get('root_pc') is None or e.get('sounding_name')=='N.C.':
                continue
            a,z = start+e['at'],start+e['end_at']
            for s in sections or [dict(kind='vocal',start_tick=a,end_tick=z)]:
                x,y = max(a,s['start_tick']),min(z,s['end_tick'])
                if s['kind']=='vocal' and y-x>=120 and not any(x<c<y for c in capos):
                    yield i,x,y,e


def _subtract(a,z,blocked):
    for x,y in sorted(blocked):
        if x>=z:
            break
        if y<=a:
            continue
        if x-a>=120:
            yield a,x
        a = max(a,y)
    if z-a>=120:
        yield a,z


def windows(project, *, precise=False, strum_reference=False):
    guitar = project['arrangements']['guitar']
    blocked = list(_regions(project))
    editable_without_sustain = []
    piano_bars = set()
    if precise:
        from default_guitar_song_plan_v25 import protected_plucks
        shared_plan = project['accompaniment_v38']['plan']
        if shared_plan.get('version') == 6 and not strum_reference:
            from accompaniment_plan_v312 import local_guitar_picking, piano_texture

            source_bars = {b['measure'] for b in shared_plan['bars']
                           if local_guitar_picking(b) or piano_texture(b, weak=True)}
            piano_bars = {b['measure'] for b in shared_plan['bars'] if piano_texture(b)}
        elif shared_plan.get('version') in (4, 5, 6):
            from default_guitar_song_plan_v26 import picking_v26
            source_bars = {b['measure'] for b in shared_plan['bars']
                           if picking_v26(b) and (b.get('leader'),b.get('style'))!=('guitar','strum')}
            source_bars.update(r['measure'] for r in shared_plan.get('recovery_events', ()))
        else:
            from default_guitar_song_plan_v24 import picking
            source_bars = {b['measure'] for b in shared_plan['bars'] if picking(b)}
        editable_without_sustain = [(a,z) for i,a,z,_ in _spans(project) if i in source_bars]
        manual_regions,fixed_ticks = protected_plucks(project)
        blocked.extend(manual_regions)
    else:
        protected = protected_indices(project)
    flags = (*PROTECTED,'manual_locked','user_locked','locked_fields','instrumental_arrangement_v2',
             'reviewed_pluck_id','selection_action_id','melody_accent')
    plucks = defaultdict(list)
    keep = set()
    for i,n in enumerate(guitar['notes']):
        t = n['start_tick']
        plucks[t].append(n)
        fixed = t in fixed_ticks if precise else i in protected
        if fixed or not ordinary(n) or any(n.get(k) for k in flags):
            keep.add(t)
    ends = {t:max(n['end_tick'] for n in group) for t,group in plucks.items()}
    for e in guitar.get('default_pattern_actions',()):
        t = e['start_tick']
        if t in ends and e.get('note_ids'):
            ends[t] = max(ends[t],t+e['action_span_ticks'])
    spans = list(_spans(project))
    for t,z in ends.items():
        if any(a<=t<b for a,b in editable_without_sustain) and not any(x<z and t<y for x,y in manual_regions):
            continue
        if (not any(a<=t<z<=b for _,a,b,_ in spans)
                or any(x<z and t<y for x,y in blocked)):
            keep.add(t)
    # 保护区从旧音的起点一直延伸到最后一根弦收音。反复扣除直至不再产生待保留拨弦。
    while True:
        excluded = [*blocked,*((t,ends[t]) for t in keep)]
        parts = defaultdict(list)
        removed = set()
        for i,a,z,e in spans:
            for lo,hi in _subtract(a,z,excluded):
                ticks = [t for t in plucks if t not in keep and lo<=t<hi]
                bar = project['harmony_v2']['measures'][i-1]
                measured = any(x<=lo<y for x,y in editable_without_sustain)
                if not measured and (lo>a or a>bar['start_tick']+e['at']):
                    lo = min(ticks,default=hi)
                elif not measured and not ticks and (hi<z or hi<bar['start_tick']+e['end_at']):
                    continue
                if hi-lo>=120:
                    parts[i].append((lo,hi,e))
                    removed.update(ticks)
        missed = plucks.keys()-keep-removed
        if not missed:
            break
        keep.update(missed)
    for i,segments in parts.items():
        b = project['harmony_v2']['measures'][i-1]
        a,z = b['start_tick'],b['end_tick']
        meter = meter_name(b.get('meter',(4,4)))
        n,d = map(int,meter.split('/'))
        full = not b.get('pickup') and sum(y-x for x,y,_ in segments)==z-a==n*1920//d
        replaced = list(chain.from_iterable(ns for t,ns in plucks.items() if a<=t<z and t in removed))
        if not replaced and i not in piano_bars:
            continue
        row = dict(measure=i,start_tick=a,end_tick=z,meter=meter,full=full,
                   pickup=bool(b.get('pickup')),ranges=[[x,y] for x,y,_ in segments])
        yield row,segments,replaced


def retained_actions(guitar,removed):
    ids = {n['default_action_id'] for n in guitar['notes']
           if n['id'] not in removed and n.get('default_action_id')}
    return [e for e in guitar.get('default_pattern_actions',()) if e['id'] in ids]
