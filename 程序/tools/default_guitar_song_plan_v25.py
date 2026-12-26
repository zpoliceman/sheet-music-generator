"""Continue recorded picking through vocal and instrumental section boundaries."""
from collections import defaultdict

from accompaniment_analysis import SongClock
from accompaniment_observations_v38 import US
from accompaniment_plan_v38 import KEY, allowed
from accompaniment_plan_v39 import background_duplicate, event_rows, onset_slot, original_candidate
from accompaniment_policy import locked, verified_motif
from default_guitar_song_plan_v24 import picking
from default_guitar_song_plan_v23 import include_transition
from default_guitar_windows_v22 import _regions
from guitar_complete_grip_motion import locked_note_ids
from harmony_v2_guitar import _digest
import default_guitar_song_plan_v24 as previous

POLICY_VERSION = 'v2.5'
GRID = 120


def recognition_config_digest():
    return _digest([POLICY_VERSION, previous.recognition_config_digest(), GRID, 2])


def window_source(project):
    return previous.window_source(project, policy_version=POLICY_VERSION)


def plan_song(*args, **kwargs):
    plan = previous.plan_song(*args, **kwargs)
    plan.update(policy_version=POLICY_VERSION, recognition_config_digest=recognition_config_digest())
    return plan


def soft_boundaries(sections):
    return {a['end_tick'] for a,b in zip(sections,sections[1:])
            if a['end_tick']==b['start_tick'] and (a['kind']=='vocal')!=(b['kind']=='vocal')}


def protected_plucks(project):
    """Return edit ranges and the complete old plucks covered by the same locks."""
    guitar = project['arrangements']['guitar']
    notes = guitar['notes']
    manual_ids = locked_note_ids(guitar)
    manual_ids.update(i for e in guitar.get('selected_pattern_actions', ()) for i in e.get('note_ids', ()))
    regions = list(_regions(dict(project, shared_analysis=dict(project['shared_analysis'], sections=[]))))
    fixed = {n['start_tick'] for n in notes if n['id'] in manual_ids or locked(guitar,n)
             or n.get('manual') or n.get('reviewed') or verified_motif(n) or n.get('foreground_id')
             or n.get('rescue_verified') or (n.get('role')=='instrumental_melody' and n.get('verified_lead'))
             or any(a<n['end_tick'] and n['start_tick']<z for a,z in regions)}
    for n in notes:
        if n['start_tick'] in fixed:
            regions.append((n['start_tick'], n['end_tick']))
    return regions, fixed


def hard_protection(project, ir=None, gate=None):
    """Reserve recorded independent leads while allowing unedited plucks to be reworked."""
    regions,fixed = protected_plucks(project)
    if ir:
        clock = SongClock(project['accepted_vocal_project'])
        snapshot = project[KEY]
        accepted = set(snapshot['plan']['attacks']) | set(snapshot['plan']['repeated_support'])
        measured = defaultdict(list)
        for r in event_rows(snapshot, clock):
            measured[r['pitch']].append(r)
        for n in ir.get('lead_voice', ()):
            family = n.get('family')
            if not (verified_motif(n) or n.get('rescue_verified') or
                    n.get('verified_attack') and family not in ('guitar', None)):
                continue
            start_us = round(n['start_seconds']*US)
            row = dict(family=family, pitch=n['pitch_midi'], start_us=start_us)
            if (not verified_motif(n) and not n.get('rescue_verified')
                    and background_duplicate(row,measured[row['pitch']],accepted)):
                continue
            a = round(clock.tick(n['start_seconds'])/GRID)*GRID
            z = max(a+GRID, round(clock.tick(n['end_seconds'])/GRID)*GRID)
            regions.append((a,z))
    if gate:
        regions.extend((n['start_tick'], n['end_tick']) for p in gate.get('foreground_phrases', ()) for n in p['events'])
    return regions, fixed


def _lead_match(row, lead_voice):
    return any(n['pitch_midi']==row['pitch'] and n.get('verified_attack')
               and abs(round(n['start_seconds']*US)-row['start_us'])<=75_000 for n in lead_voice)


def _capo_edges(guitar):
    return {r['start_tick'] for r in guitar.get('configuration', {}).get('capo_segments', ())}


def _play(project, plan, spans, *, gate=None, protection=(), lead_voice=()):
    if not spans:
        return [], []
    from instrumental_arrangement_v2 import _merge
    snapshot = project[KEY]
    shared = snapshot['plan']
    guitar = project['arrangements']['guitar']
    voice = project['accepted_vocal_project']
    clock = SongClock(voice)
    spans = _merge(spans)
    if gate is None:
        gate = dict(timeline_v38=shared['gate'], terminal_start_us=shared['terminal_start_us'],
                    quiet_us=snapshot['observations'].get('quiet_us', ()))
        protection,_ = hard_protection(project)
    capo_edges = _capo_edges(guitar)
    hard_starts = sorted(capo_edges | {a for a,z in protection} | {shared['terminal_start_tick']} |
                         {r['start_tick'] for r in gate['timeline_v38'] if r['state']=='ambient_rest'})
    soft = soft_boundaries(shared['effective_sections'])
    accepted = set(shared['attacks']) | set(shared['repeated_support'])
    repeats = set(shared['repeated_support'])
    by_tick = defaultdict(dict)
    stops = {}
    for measured in event_rows(snapshot, clock):
        r = original_candidate(measured,'guitar',clock)
        if r is None or r['id'] not in accepted:
            continue
        raw = clock.tick(r['start_us']/US)
        tick = max(0, round(raw/GRID)*GRID)
        lead = _lead_match(r,lead_voice)
        t = onset_slot(gate, clock, r['start_us'], tick, lead=lead, barriers=protection, cuts=capo_edges)
        if t is None:
            continue
        end = next((z for a,z in spans if a<=t<z), None)
        if end is None:
            continue
        stop = max(end, t+GRID) if end in soft else end
        stop = min(stop, next((x for x in hard_starts if x>t), clock.total_ticks))
        if stop-t<GRID:
            continue
        existing = by_tick[t].get(r['pitch'])
        rank = (abs(raw-t),-len(r['views']),-r['rise_db'],r['id'])
        if existing and rank>=existing['rank']:
            continue
        by_tick[t][r['pitch']] = dict(r, rank=rank, recovered=r['id'] in repeats, verified_lead=lead,
                                      end_tick=min(stop,t+max(GRID,round((r['end_tick']-t)/GRID)*GRID)))
        stops[t] = stop
    groups = previous._picking_groups(project, by_tick)
    # A lead-only interval can carry a single, independently matched attack.
    groups = [g for g in groups if allowed(gate['timeline_v38'],g['tick']) or
              len(g['rows'])==1 and g['rows'][0]['verified_lead']]
    paths = previous.solve_phrase(groups, clock, guitar.get('configuration', {}), precise=True)
    actions, notes = previous._write_picking(paths, stops)
    for event in actions:
        tick = event['start_tick']
        if not allowed(gate['timeline_v38'],tick):
            event['verified_lead'] = True
    lead_notes = {i for e in actions if e.get('verified_lead') for i in e['note_ids']}
    for n in notes:
        if n['id'] in lead_notes:
            n['verified_lead'] = True
    return actions, notes


def realize(project, plan, windows, record):
    return previous.realize(project,plan,windows,record,play=_play)


def picking_validator(guitar, snapshot, gate, clock, *, protection=(), fixed_ticks=(), lead_voice=()):
    plan = snapshot['plan']
    refs = set(plan['attacks']) | set(plan['repeated_support'])
    measured = {r['id']:original_candidate(r,'guitar',clock) for r in event_rows(snapshot,clock) if r['id'] in refs}
    capo_edges = _capo_edges(guitar)

    def valid(note):
        row = measured.get(note['source_picking_ref'])
        if row is None or note['pitch_midi']!=row['pitch']:
            return False
        tick = note['start_tick']
        proposed = max(0,round(clock.tick(row['start_us']/US)/GRID)*GRID)
        lead = bool(note.get('verified_lead')) and _lead_match(row,lead_voice)
        return onset_slot(gate,clock,row['start_us'],proposed,lead=lead,bounds=(tick,tick+1),
                          barriers=() if tick in fixed_ticks else protection,cuts=capo_edges)==tick

    return valid


def verify_picking(guitar, snapshot, gate, clock, *, protection=(), fixed_ticks=(), lead_voice=()):
    valid = picking_validator(guitar,snapshot,gate,clock,protection=protection,fixed_ticks=fixed_ticks,lead_voice=lead_voice)
    played = {}
    used = set()
    for n in guitar['notes']:
        if 'source_picking_ref' not in n:
            continue
        ref = n['source_picking_ref']
        if ref in used or not valid(n):
            raise ValueError('协议 6 拨弦与最终门控、原始音高或起音不符')
        played[n['id']] = ref
        used.add(ref)
    for action in guitar['default_pattern_actions']:
        if action.get('realization_kind')=='source_picking':
            refs = [played.pop(ident,None) for ident in action['note_ids']]
            if None in refs or refs!=action['evidence_refs'] or len(refs)!=len(set(refs)):
                raise ValueError('协议 6 拨弦动作与实际音符不符')
    if played:
        raise ValueError('协议 6 拨弦缺少已绑定的动作')


def _replace(guitar, claims, protected, actions, notes):
    source_refs = {n['source_picking_ref'] for n in notes if 'source_picking_ref' in n}
    recovery_refs = {n['source_recovery_ref'] for n in notes if 'source_recovery_ref' in n}
    removed = {n['id'] for n in guitar['notes'] if n['start_tick'] not in protected
               and (n.get('source_picking_ref') in source_refs or n.get('source_recovery_ref') in recovery_refs
                    or any(a<=n['start_tick']<z for a,z in claims))}
    for event in guitar['attack_events'] + guitar['default_pattern_actions']:
        ids = set(event.get('note_ids', ()))
        if ids & removed and event['start_tick'] not in protected:
            removed.update(ids)
    actual = [dict(e, source='default_right_hand_v2', stroke=None,
                   right_hand_duration_ticks=e['action_span_ticks'],right_hand_duration_source='default_right_hand_v2')
              for e in actions]
    for key, extra in (('notes', notes), ('attack_events', actual), ('default_pattern_actions', actions)):
        kept = [n for n in guitar[key] if n.get('id') not in removed and not removed.intersection(n.get('note_ids', ()))]
        guitar[key] = sorted(kept+extra,key=lambda n:n['start_tick'])


def bridge(project, gate, ir):
    from instrumental_arrangement_v2 import _merge, _protection, _subtract
    from instrumental_pure_strum_v3 import _classify
    from guitar_variable_repeat import measure_timeline
    from default_guitar_patterns import meter_name

    g = project['arrangements']['guitar']
    plan = g['default_right_hand_plan']
    shared = project[KEY]['plan']
    sections = shared['effective_sections']
    clock = SongClock(project['accepted_vocal_project'])
    bars = measure_timeline(project)
    chords = [dict(e,start_tick=b['start_tick']+e['at'],end_tick=b['start_tick']+e['end_at'])
              for b in project['harmony_v2']['measures'] for e in b['events']]
    _,_,protected,fixed,_,manual = _protection(project,clock,ir.get('sections',[]))
    hard, fixed_ticks = hard_protection(project, ir, gate)
    instrument = ir.get('sections', ())
    pure = [(s['start_tick'],s['end_tick']) for s in instrument
            if not _classify(s,ir,g,project['shared_analysis'],chords,bars,clock,
                             manual,fixed,gate,protected,[])['reasons']]
    editing = {b['measure']:b for b in plan['bar_assignments']}
    spans = []
    for b in shared['bars']:
        number = b['measure']
        row = editing.get(number, {})
        kind = row.get('realization_kind')
        if kind=='transcribed_strum' or not (kind=='source_picking' or picking(b)):
            continue
        a,z = b['start_tick'], b['end_tick']
        parts = [(max(a,s['start_tick']),min(z,s['end_tick']),s['kind']) for s in sections
                 if s['start_tick']<z and a<s['end_tick']]
        for x,y,role in parts:
            if role=='vocal' and (x,y)==(a,z) and kind!='source_picking':
                continue
            blocks = hard if role=='vocal' else _merge([*hard,*pure])
            for left,right in _subtract(x,y,_merge(blocks)):
                spans.append((left,right,number,role))
    actions, notes = _play(project,plan,[(a,z) for a,z,_,_ in spans],gate=gate,protection=hard,
                           lead_voice=ir.get('lead_voice', ()))
    claims = []
    for a,z,number,role in spans:
        if not any(a<=e['start_tick']<z for e in actions):
            continue
        claims.append((a,z))
        if role!='vocal':
            continue
        b = bars[number-1]
        row = editing.get(number)
        if row is None:
            row = dict(measure=number,start_tick=b['start_tick'],end_tick=b['end_tick'],full=False,
                       pickup=bool(b.get('pickup')),meter=meter_name(b['meter']),dynamic='mp',
                       ranges=[],category='arpeggio',local_grip_fallback=False)
            editing[number] = row
            plan['bar_assignments'].append(row)
            plan['arpeggio_bar_count'] += 1
        row.update(realization_kind='source_picking',pattern_id='SOURCE_PICKING',
                   confirmed_stop=False, continuity_reason='source_picking_handoff',
                   ranges=[list(pair) for pair in _merge([*map(tuple,row['ranges']),(a,z)])])
    for n in notes:
        t = n['start_tick']
        n['section'] = next((role for a,z,_,role in spans if a<=t<z),'vocal')
    if claims:
        _replace(g,_merge(claims),fixed_ticks,actions,notes)
    plan['bar_assignments'].sort(key=lambda b:b['start_tick'])
    refresh_picking_ranges(g)


def refresh_picking_ranges(guitar):
    from instrumental_arrangement_v2 import _merge
    guitar['default_right_hand_plan']['picking_ranges'] = [list(pair) for pair in _merge(
        [(n['start_tick'],n['end_tick']) for n in guitar['notes'] if 'source_picking_ref' in n])]
