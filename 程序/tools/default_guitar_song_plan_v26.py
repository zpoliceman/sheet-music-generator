"""Grid-aware exact-pitch guitar picking, including a backing guitar under pads."""
from bisect import bisect_left
from collections import defaultdict
from math import ceil

from accompaniment_analysis import SongClock
from accompaniment_observations_v38 import US
from accompaniment_plan_v38 import KEY, allowed
from accompaniment_plan_v310 import (FINE_GRID, GRID, accepted_guitar, bar_index, grid_slot,
                                     onset_clusters, onset_slot, pinch_width)
from default_guitar_song_plan_v23 import include_transition
import default_guitar_song_plan_v24 as previous
from default_guitar_song_plan_v25 import (_capo_edges, _lead_match, _replace, hard_protection,
                                         protected_plucks, refresh_picking_ranges, soft_boundaries)
from guitar_capo import capo_at
from guitar_strum_continuity import observe
from harmony_v2_guitar import _digest
from measure_row_policy import MINIMUM_NOTE_MM

POLICY_VERSION = 'v2.6'
PRINT_ONSETS_PER_QUARTER = 4
# A4 portrait with 6 mm side margins and a further 6 mm for row-edge clearance.
PRINT_ROW_MM = 192
PRINT_MIN_LOCAL_ONSETS_PER_QUARTER = 3
PICKING_GAP_TICKS = 360


def recognition_config_digest():
    return _digest([POLICY_VERSION, previous.recognition_config_digest(), GRID, FINE_GRID,
                    PRINT_ONSETS_PER_QUARTER, MINIMUM_NOTE_MM, PRINT_ROW_MM,
                    PRINT_MIN_LOCAL_ONSETS_PER_QUARTER, PICKING_GAP_TICKS])


def window_source(project):
    return previous.window_source(project,policy_version=POLICY_VERSION)


def _guitar_dominant(route):
    return (route.get('leader')=='guitar' and (route['routes']['guitar']['coverage'] or 0)>=.48
            and route.get('guitar_backing',{}).get('cluster_count',0)>=4)


def _piano_led(route):
    return (route.get('leader')=='piano'
            and (route.get('routes',{}).get('guitar',{}).get('coverage') or 0)<.48)


def picking_v26(route, detail=None, bar=None):
    if _piano_led(route) or detail is None and route.get('strong_drums'):
        return False
    detail = route if detail is None else detail
    backing = route.get('guitar_backing',{})
    return (bool(route.get('routes') and previous.picking(route))
            or bool(backing.get('continuous_picking') and not detail.get('strong_drums')
                    and detail.get('piano_share',0)<=.45))


def smooth_v26(assignments, details, shared):
    """Confirm sweep phrases first, then admit locally supported picking in the remaining bars."""
    levels = sorted(r['rms'] for r in details.values() if r['rms']>0)
    loud = levels[len(levels)*3//4] if levels else 0
    routes = {r['start_tick']:r for r in shared['bars']}
    phrases = []
    for b in assignments:
        detail = details[b['measure']]
        if not phrases or not previous._linked(last_bar,b,last_detail,detail,shared['gate']):
            phrases.append([])
        phrases[-1].append((b,detail,routes.get(b['start_tick'],{})))
        last_bar,last_detail = b,detail
    proof = []
    for number,phrase in enumerate(phrases):
        seeds = []
        sweeping = False
        for b,r,route in phrase:
            reason = previous.admission(r,sweeping,loud)
            if b.get('nominal_strum') or b['realization_kind']=='transcribed_strum':
                reason = reason or 'accepted_transcription'
            sweeping = bool(reason)
            if reason:
                seeds.append(('transcribed_strum',reason))
            elif route.get('routes') and previous.picking(route):
                seeds.append(('source_picking','source_pattern'))
            elif (route.get('leader'),route.get('style'))!=('guitar','strum') and picking_v26(route,r,b):
                seeds.append(('source_picking','coexisting_guitar_picking'))
            else:
                seeds.append(('template',None))
        resolved = []
        for i,((b,r,route),(kind,reason)) in enumerate(zip(phrase,seeds)):
            left = seeds[i-1][0] if i else None
            right = seeds[i+1][0] if i+1<len(phrase) else None
            window = seeds if len(seeds)<=8 else seeds[max(0,i-2):i+3]
            fraction = sum(k=='transcribed_strum' for k,_ in window)/len(window)
            neighbor = 'transcribed_strum' in (left,right)
            context = previous.admission(r,True,loud) if neighbor else None
            pulse = len(r['slots'])>=2 and (r['guitar_share']>=.55 or route.get('leader')=='guitar')
            supported = r['valid'] and (r['ge2']>=1 and r['guitar_share']>=.38 and r['chord_match']>=.6
                                        or pulse and (r['strong_drums'] or route.get('style')=='strum'))
            if kind!='transcribed_strum' and not r.get('cadence'):
                edge = i==0 or i+1==len(phrase) or not neighbor and fraction>=.5
                guitar_edge = route.get('leader')=='guitar' and route.get('style')=='strum'
                if (neighbor and fraction>=1/3 and r['valid'] and route.get('leader')=='guitar'
                        and r['ge2']>=6 and r['r2']>=.42 and r['guitar_share']>=.52 and r['chord_match']>=.82):
                    kind,reason = 'transcribed_strum','adjacent_chord_clusters'
                elif (edge or neighbor) and guitar_edge and (fraction>=.5 or neighbor):
                    kind,reason = 'transcribed_strum','phrase_majority'
                elif context or left==right=='transcribed_strum' and (supported or pulse):
                    kind,reason = 'transcribed_strum',context or 'between_sweeps'
                elif fraction>=.5 and supported:
                    kind,reason = 'transcribed_strum','phrase_majority'
                elif (kind=='template' and not r['strong_drums'] and r.get('piano_share',0)<=.45
                      and b.get('guitar_observed') and r['valid'] and not _piano_led(route)
                      and (route.get('guitar_backing',{}).get('continuous_picking') or _guitar_dominant(route))):
                    kind,reason = 'source_picking','guitar_picking_fallback'
            resolved.append((kind,reason,fraction))
        for i,((b,r,route),(kind,reason,fraction)) in enumerate(zip(phrase,resolved)):
            if (kind=='template' and 0<i<len(phrase)-1 and not r.get('cadence')
                    and resolved[i-1][0]==resolved[i+1][0]=='source_picking'
                    and not r['strong_drums'] and r.get('piano_share',0)<=.6 and not _piano_led(route)
                    and (b.get('guitar_observed') or r.get('guitar_count',0)>0)):
                kind,reason = 'source_picking','between_picking'
            if kind!='template':
                b.update(realization_kind=kind,reference_pattern_id=b.get('reference_pattern_id',b['pattern_id']),
                         pattern_id=kind.upper(),continuity_reason=reason)
            b['picking_grid'] = route.get('picking_grid',GRID) if kind=='source_picking' else GRID
            proof.append(dict(measure=b['measure'],reason=reason,kind=kind,phrase=number,sweep_share=round(fraction,4)))
    return proof


def plan_song(project,bars,library,digest,vocal_strum_evidence,*,strum_evidence,split_windows=None):
    nominal = previous.nominal_strums(project,bars,library,digest,vocal_strum_evidence,strum_evidence)
    plan = previous.legacy.plan_song(project,bars,library,digest,vocal_strum_evidence,
                                    strum_evidence=strum_evidence,split_windows=split_windows)
    assignments = plan['bar_assignments']
    details = observe(project,assignments,vocal_strum_evidence)
    snapshot = project[KEY]
    shared = snapshot['plan']
    clock = SongClock(project['accepted_vocal_project'])
    attacks = [clock.tick(r['start_us']/US) for r in accepted_guitar(snapshot,clock,include_repeats=False)]
    for b in assignments:
        b['nominal_strum'] = b['measure'] in nominal
        b['guitar_observed'] = any(a<=t<z for a,z in b['ranges'] for t in attacks)
    proof = smooth_v26(assignments,details,shared)
    continuity = dict(plan['continuity_evidence'],v26=proof,nominal_strums=sorted(nominal),metrics_digest=_digest(details))
    plan.update(policy_version=POLICY_VERSION,recognition_config_digest=recognition_config_digest(),
                shared_plan_digest=shared['digest'],continuity_evidence=continuity,
                continuity_evidence_digest=_digest(continuity),picking_ranges=[],out_of_range_picking_events=[],
                picking_spacing_omissions=[])
    return plan


def _clusters(snapshot, clock):
    bars = snapshot['plan']['bars']
    starts = [b['start_tick'] for b in bars]
    grouped = defaultdict(list)
    for r in accepted_guitar(snapshot,clock):
        i = bar_index(bars,starts,clock.tick(r['start_us']/US))
        if i is not None:
            grouped[i].append(r)
    for i,rows in sorted(grouped.items()):
        b = bars[i]
        grid = b['picking_grid']
        for cluster in onset_clusters(rows,pinch_width(b,clock,grid)):
            yield b,grid,cluster


def _place(clock, gate, bar, grid, cluster, repeats, protection, capo_edges, lead_voice):
    a,z = bar['start_tick'],bar['end_tick']
    raw = cluster[0]['start_us']
    lead = len(cluster)==1 and cluster[0]['id'] not in repeats and _lead_match(cluster[0],lead_voice)
    proposed = grid_slot(bar,clock.tick(raw/US),grid)
    t = onset_slot(gate,clock,raw,proposed,grid=grid,lead=lead,bounds=(a,z),
                   barriers=protection,cuts=capo_edges)
    if t is not None:
        span = max(0,clock.tick(cluster[-1]['start_us']/US)-clock.tick(raw/US))
        # Use only the chosen anchor while testing each note's own source time.
        valid = [cluster[0],*(r for r in cluster[1:] if onset_slot(
                 gate,clock,r['start_us'],t,grid=grid+span,lead=lead,bounds=(t,t+1),
                 barriers=protection,cuts=capo_edges)==t)]
        return t,valid,lead
    return None,[],False


def _fit_picking_density(groups,bars,plan,vocal=(),fixed_ticks=()):
    """Apply the sixteenth-note budget, then allow for local lyric width on A4."""
    dense = defaultdict(list)
    by_bar = defaultdict(set)
    for group in groups:
        by_bar[group['measure']].add(group['tick'])
        if group['picking_grid']==FINE_GRID:
            dense[group['measure']].append(group)
    if not dense:
        return groups
    numbers = sorted(bars)
    timeline = [bars[n] for n in numbers]
    starts = [b['start_tick'] for b in timeline]
    lengths = {n:b['end_tick']-b['start_tick'] for n,b in bars.items()}
    fixed_ticks = set(fixed_ticks)
    lyric_mm = defaultdict(float)
    for event in vocal:
        text = (event.get('lyric') or {}).get('text')
        if text and (i:=bar_index(timeline,starts,event['start_tick'])) is not None:
            # Approximate the 9.75 pt lyric advances. The tab and words share
            # these columns, so count only part of the lyric width against tab.
            lyric_mm[numbers[i]] += .42*(.8+sum(3.4 if ord(c)>=0x2E80 else 1.8 for c in text))
    for tick in fixed_ticks:
        if (i:=bar_index(timeline,starts,tick)) is not None:
            by_bar[numbers[i]].add(tick)
    ticks = sorted(set(fixed_ticks) | {g['tick'] for g in groups})
    omitted = set()
    decisions = {r['start_tick']:r for r in plan.get('picking_spacing_omissions', ())}
    limits = {}
    opening_ticks = set()
    for number, candidates in dense.items():
        limits[number] = lengths[number]/480
        opening = candidates[0]
        if opening['tick']==min(by_bar[number]) and any(not r.get('recovered') for r in opening['rows']):
            opening_ticks.add(opening['tick'])
        for g in candidates:
            decisions.pop(g['tick'],None)

    def removal_rank(g):
        t = g['tick']
        i = bisect_left(ticks,t)
        bar = bars[g['measure']]
        before = ticks[i-1] if i else bar['start_tick']
        after = ticks[i+1] if i+1<len(ticks) else bar['end_tick']
        gap = after-before
        relative = t-bar['start_tick']
        rows = g['rows']
        return (t in opening_ticks or gap>=PICKING_GAP_TICKS,sum(not r.get('recovered') for r in rows),
                relative%GRID==0,relative%(2*GRID)==0,gap,
                max(len(r['views']) for r in rows),max(r['rise_db'] for r in rows),-t)

    def omit(g):
        number,t = g['measure'],g['tick']
        dense[number].remove(g)
        by_bar[number].discard(t)
        ticks.remove(t)
        omitted.add(t)
        decisions[t] = dict(measure=number,start_tick=t,reason='print_spacing',
                            evidence_refs=[r['id'] for r in g['rows']])

    for number,candidates in dense.items():
        limit = ceil(limits[number]*PRINT_ONSETS_PER_QUARTER)
        while len(candidates)>limit:
            omit(min(candidates,key=removal_rank))

    for first in range(len(numbers)-2):
        window = numbers[first:first+3]
        duration = sum(lengths[n] for n in window)
        width = {n:PRINT_ROW_MM*lengths[n]/duration for n in window}

        def excess(n):
            return MINIMUM_NOTE_MM*len(by_bar[n])+lyric_mm[n]-width[n]

        while True:
            eligible = [n for n in window if n in dense and excess(n)>0 and lyric_mm[n]
                        and len(dense[n])>ceil(limits[n]*PRINT_MIN_LOCAL_ONSETS_PER_QUARTER)]
            if not eligible:
                break
            viable = [g for n in eligible for g in dense[n] if not removal_rank(g)[0]]
            if not viable:
                break
            omit(min(viable,key=lambda g:(-excess(g['measure']),removal_rank(g))))
    plan['picking_spacing_omissions'] = [decisions[t] for t in sorted(decisions)]
    return [g for g in groups if g['tick'] not in omitted]


def _play(project,plan,spans,*,gate=None,protection=(),lead_voice=(),fixed=()):
    if not spans:
        return [],[]
    from instrumental_arrangement_v2 import _merge
    snapshot = project[KEY]
    shared = snapshot['plan']
    guitar = project['arrangements']['guitar']
    clock = SongClock(project['accepted_vocal_project'])
    spans = _merge(spans)
    if gate is None:
        gate = dict(timeline_v38=shared['gate'],terminal_start_us=shared['terminal_start_us'],
                    quiet_us=snapshot['observations'].get('quiet_us', ()))
        protection,_ = hard_protection(project)
    edges = _capo_edges(guitar)
    hard = sorted(edges | {a for a,_ in protection} | {shared['terminal_start_tick']} |
                  {r['start_tick'] for r in gate['timeline_v38'] if r['state']=='ambient_rest'})
    repeats = set(shared['repeated_support'])
    by_tick = defaultdict(dict)
    stops,grids = {},{}
    dropped = {r['id']:r for r in plan.get('out_of_range_picking_events', ())}
    for b,grid,cluster in _clusters(snapshot,clock):
        t,rows,lead = _place(clock,gate,b,grid,cluster,repeats,protection,edges,lead_voice)
        if t is None or (end:=next((z for a,z in spans if a<=t<z),None)) is None:
            continue
        stop = min(end,next((x for x in hard if x>t),clock.total_ticks))
        if stop-t<grid:
            continue
        capo = capo_at(guitar,t)
        for r in rows:
            pitch = r['pitch']
            if not 40+capo<=pitch<=76+capo:
                dropped[r['id']] = dict(id=r['id'],pitch=pitch,measure=b['measure'],capo=capo)
                continue
            rank = (abs(clock.tick(r['start_us']/US)-t),-len(r['views']),-r['rise_db'],r['id'])
            prior = by_tick[t].get(pitch)
            if prior and prior['rank']<=rank:
                continue
            end_tick = min(stop,t+max(grid,round((r['end_tick']-t)/grid)*grid))
            by_tick[t][pitch] = dict(r,rank=rank,recovered=r['id'] in repeats,verified_lead=lead,end_tick=end_tick)
            stops[t],grids[t] = stop,grid
    plan['out_of_range_picking_events'] = [dropped[i] for i in sorted(dropped)]
    groups = previous._picking_groups(project,by_tick)
    for group in groups:
        group['picking_grid'] = grids[group['tick']]
    retained = [n for n in fixed if not any(a<=n['start_tick']<z for a,z in spans)]
    outside = {n['start_tick'] for n in guitar['notes'] if not any(a<=n['start_tick']<z for a,z in spans)}
    groups = _fit_picking_density(groups,{b['measure']:b for b in shared['bars']},plan,
                                  clock.project['events'],outside)
    paths = previous.solve_phrase(groups,clock,guitar.get('configuration', {}),precise=True,fixed=retained)
    actions,notes = _write_picking(paths,stops)
    for event in actions:
        if not allowed(gate['timeline_v38'],event['start_tick']):
            event['verified_lead'] = True
    leads = {i for e in actions if e.get('verified_lead') for i in e['note_ids']}
    for note in notes:
        if note['id'] in leads:
            note['verified_lead'] = True
    return actions,notes


def _write_picking(paths,stops):
    return previous._write_picking(paths,stops,exact_release=True)


def realize(project,plan,windows,record):
    return previous.realize(project,plan,windows,record,play=_play)


def picking_validator(guitar,snapshot,gate,clock,*,protection=(),fixed_ticks=(),lead_voice=()):
    repeats = set(snapshot['plan']['repeated_support'])
    edges = _capo_edges(guitar)
    fixed = set(fixed_ticks)
    expected = {}
    for b,grid,cluster in _clusters(snapshot,clock):
        t,rows,lead = _place(clock,gate,b,grid,cluster,repeats,protection,edges,lead_voice)
        if fixed:
            held,held_rows,held_lead = _place(clock,gate,b,grid,cluster,repeats,(),edges,lead_voice)
            if held in fixed:
                t,rows,lead = held,held_rows,held_lead
        for r in rows:
            expected[r['id']] = t,r['pitch'],lead,t+max(grid,round((r['end_tick']-t)/grid)*grid)

    def valid(note):
        found = expected.get(note.get('source_picking_ref'))
        if found is None:
            return False
        t,pitch,lead,end = found
        capo = capo_at(guitar,t)
        return (note['start_tick']==t and note['pitch_midi']==pitch and 40+capo<=pitch<=76+capo
                and t<note['end_tick']<=end and (allowed(gate['timeline_v38'],t) or lead and note.get('verified_lead')))

    return valid


def verify_picking(guitar,snapshot,gate,clock,*,protection=(),fixed_ticks=(),lead_voice=()):
    valid = picking_validator(guitar,snapshot,gate,clock,protection=protection,
                              fixed_ticks=fixed_ticks,lead_voice=lead_voice)
    played,used = {},set()
    for note in guitar['notes']:
        if 'source_picking_ref' in note:
            ref = note['source_picking_ref']
            if ref in used or not valid(note):
                raise ValueError('协议 7 拨弦与最终门控、原始音高或共同起音不符')
            used.add(ref)
            played[note['id']] = note
    bars = {b['measure']:b for b in snapshot['plan']['bars']}
    seen_ticks = set()
    for action in guitar['default_pattern_actions']:
        if action.get('realization_kind')!='source_picking':
            continue
        notes = [played.pop(i,None) for i in action['note_ids']]
        b = bars.get(action['measure'])
        tick = action['start_tick']
        if (not b or action.get('picking_grid')!=b['picking_grid'] or not notes or None in notes
                or not b['start_tick']<=tick<b['end_tick'] or tick in seen_ticks
                or (tick-b['start_tick'])%b['picking_grid']
                or any(n['start_tick']!=tick for n in notes)
                or [n['source_picking_ref'] for n in notes]!=action['evidence_refs']):
            raise ValueError('协议 7 拨弦动作与小节网格或音符绑定不符')
        seen_ticks.add(tick)
    if played:
        raise ValueError('协议 7 拨弦缺少已绑定的动作')


def bridge(project,gate,ir,*,play=None,refresh=None,recovered_measures=(),admit=None,protect=hard_protection):
    from default_guitar_patterns import meter_name
    from guitar_variable_repeat import measure_timeline
    from instrumental_arrangement_v2 import _merge, _protection, _subtract
    from instrumental_pure_strum_v3 import _classify

    guitar = project['arrangements']['guitar']
    plan = guitar['default_right_hand_plan']
    shared = project[KEY]['plan']
    clock = SongClock(project['accepted_vocal_project'])
    bars = measure_timeline(project)
    chords = [dict(e,start_tick=b['start_tick']+e['at'],end_tick=b['start_tick']+e['end_at'])
              for b in project['harmony_v2']['measures'] for e in b['events']]
    sections = ir.get('sections', ())
    _,_,protected,fixed,_,manual = _protection(project,clock,sections)
    hard,fixed_ticks = protect(project,ir,gate)
    pure = [(s['start_tick'],s['end_tick']) for s in sections
            if not _classify(s,ir,guitar,project['shared_analysis'],chords,bars,clock,
                             manual,fixed,gate,protected,[])['reasons']]
    assignments = {b['measure']:b for b in plan['bar_assignments']}
    spans = []
    for b in shared['bars']:
        number = b['measure']
        row = assignments.get(number)
        kind = row['realization_kind'] if row else None
        recovered = number in recovered_measures and not b.get('confirmed_strum')
        accepted = (admit(b, row) if admit is not None else
                    kind!='transcribed_strum' and (not _piano_led(b) or recovered)
                    and (kind=='source_picking' or picking_v26(b) or recovered))
        if not accepted:
            continue
        a,z = b['start_tick'],b['end_tick']
        editable = row['ranges'] if row and not row['full'] else [(a,z)]
        for s in shared['effective_sections']:
            role = s['kind']
            x,y = max(a,s['start_tick']),min(z,s['end_tick'])
            if x>=y or role=='vocal' and (x,y)==(a,z) and kind!='source_picking' and not recovered:
                continue
            blocks = _merge(hard if role=='vocal' else [*hard,*pure])
            for lo,hi in editable:
                if max(x,lo)<min(y,hi):
                    spans.extend((left,right,number,role)
                                 for left,right in _subtract(max(x,lo),min(y,hi),blocks))
    actions,notes = (play or _play)(project,plan,[(a,z) for a,z,_,_ in spans],gate=gate,
                                   protection=hard,lead_voice=ir.get('lead_voice', ()),fixed=fixed)
    claims = []
    for a,z,number,role in spans:
        sounded = notes if play is not None else actions
        if not any(a<=e['start_tick']<z for e in sounded):
            continue
        claims.append((a,z))
        if role!='vocal':
            continue
        row = assignments.get(number)
        if row is None:
            b = bars[number-1]
            row = dict(measure=number,start_tick=b['start_tick'],end_tick=b['end_tick'],full=False,
                       pickup=bool(b.get('pickup')),meter=meter_name(b['meter']),dynamic='mp',
                       ranges=[],category='arpeggio',local_grip_fallback=False)
            assignments[number] = row
            plan['bar_assignments'].append(row)
            plan['arpeggio_bar_count'] += 1
        grid = next(e['picking_grid'] for e in sounded if a<=e['start_tick']<z)
        row.update(realization_kind='source_picking',pattern_id='SOURCE_PICKING',picking_grid=grid,
                   confirmed_stop=False,continuity_reason=row.get('continuity_reason','source_picking_handoff'),
                   ranges=[list(pair) for pair in _merge([*map(tuple,row['ranges']),(a,z)])])
    for n in notes:
        n['section'] = next(role for a,z,_,role in spans if a<=n['start_tick']<z)
    if claims:
        _replace(guitar,_merge(claims),fixed_ticks,actions,notes)
    plan['bar_assignments'].sort(key=lambda b:b['start_tick'])
    (refresh or refresh_picking_ranges)(guitar)


def fine_picking_ticks(guitar):
    """Read the fine-grid onsets whose action IDs and observation refs still match live notes."""
    from accompaniment_policy import uses_v310_plan, uses_v311_plan
    plan = guitar.get('default_right_hand_plan',{})
    policy = guitar.get('default_right_hand_policy_version',plan.get('policy_version'))
    if uses_v311_plan(policy):
        from default_guitar_song_plan_v27 import fine_picking_ticks as fine_v27
        return fine_v27(guitar)
    if not uses_v310_plan(policy):
        return set()
    notes = {n['id']:n for n in guitar['notes']}
    ticks = set()
    for e in guitar.get('default_pattern_actions', ()):
        if e.get('realization_kind')=='source_picking' and e.get('picking_grid')==FINE_GRID and e.get('evidence_refs'):
            actual = [notes.get(i) for i in e['note_ids']]
            if (all(n and n['start_tick']==e['start_tick'] and n.get('default_action_id')==e['id'] for n in actual)
                    and [n.get('source_picking_ref') for n in actual]==e['evidence_refs']):
                ticks.add(e['start_tick'])
    return ticks
