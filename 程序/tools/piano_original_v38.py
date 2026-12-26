"""协议 5 的钢琴实奏。源观测、候选、实际按键和记谱终点分别记录。"""
from bisect import bisect_right
from collections import defaultdict
from functools import lru_cache
from itertools import groupby, product
from math import dist, floor
from types import SimpleNamespace

from accompaniment_observations_v38 import US, sealed, check
from accompaniment_plan_v38 import allowed, backing_limit
from accompaniment_policy import ordered_total, uses_precise_plan, uses_v310_plan, uses_v311_plan, uses_v312_plan
from piano_v2_fingering import (FingeringError, _options, contact, get_profile,
                                minimum_move_ms, solve_fingering)
from piano_v2_patterns import GRID
from piano_v2_pedal import check_bass_mud, plan_pedal, simulate_sounding_spans
from piano_v2_validate import validate_playability
from piano_v2_source import _digest

KEY = 'piano_original_v38'
RULES = dict(version=2,grid=GRID,reattack_db=2.5,release_gap=.042,profile='standard_easy')
RULES_V39 = dict(RULES, version=3, sustain_decay_db_per_second=7, minimum_strike_us=65_000)
RULES_V310 = dict(RULES_V39, version=4)
RULES_V311 = dict(RULES_V310, version=5)
LEVELS = ('remove_duplicate','redistribute','octave','simplify_chord','omit_weak_attack')
ORIGINAL = ('original_mirror','original_plus_lead')


def _slot(t,bar,grid=GRID):
    return bar['start_tick']+round((t-bar['start_tick'])/grid)*grid


def _inside(rows,t):
    return next((r for r in rows if r['start_tick']<=t<r['end_tick']),None)


def _channel(role,actions,*,protocol=None,tick=None):
    mode = role.get('routes',{}).get('piano',{}).get('mode')
    if mode in ORIGINAL:
        return 'piano_original'
    if uses_v312_plan(protocol):
        actions = _original_guitar_actions(actions)
    if uses_v310_plan(protocol) or protocol is None and 'picking_grid' in role:
        actual = [e for e in actions if e['realization_kind'] in ('source_picking','transcribed_strum')
                  and (tick is None or e['start_tick']<=tick<e['start_tick']+e['action_span_ticks'])]
        if actual:
            return 'guitar_'+('picking' if actual[0]['realization_kind']=='source_picking' else 'strum')
        if actions and tick is not None:
            return None
    if any(e['realization_kind']=='transcribed_strum' for e in actions):
        return 'guitar_strum'
    if role.get('leader')=='guitar' and (mode=='cross_adapt' or role.get('foreground_ids')):
        return 'guitar_'+('strum' if role.get('style')=='strum' else 'picking')
    if any(e['realization_kind']=='source_picking' for e in actions):
        return 'guitar_picking'
    return None


def _strike(r,previous):
    """已按住的同音再次出现时，要求原音高频带有新的独立能量增长。"""
    if previous is None:
        return True
    gap = (r['start_us']-previous['end_us'])/1e6
    rise = r.get('rise_db',0.)
    level = r.get('band_db',-120.)
    sustained = previous.get('sustain_db',-120.)
    if r['start_us']-previous['start_us']<65000:
        return False
    if r.get('contrast_db',0)<2:
        return False
    if gap>.25 and rise>=1.5:
        return True
    return rise>=RULES['reattack_db'] and (level>=sustained-3 or rise>=6)


def _strike_v39(r, previous):
    if previous is None:
        return True
    elapsed = r['start_us']-previous['start_us']
    gap = r['start_us']-previous['end_us']
    rise = r['rise_db']
    contrast = r['contrast_db']
    views = len(set(r['views']))
    if elapsed<RULES_V39['minimum_strike_us'] or contrast<2.6:
        return False
    if gap>250_000 and rise>=1.5:
        return True
    if rise<2.5:
        return False
    if rise>=6 or (views>=3 and contrast>=4.5 and rise>=3.5):
        return True
    # The saved sustain sample is at most 320 ms after the prior attack. A
    # continuation updates that envelope sample without resetting the strike time.
    sustain_us, sustain = previous.get('envelope', (min(previous['start_us']+320_000,
        max(previous['start_us'], previous['end_us']-96_000)), previous['sustain_db']))
    decay = max(0,r['start_us']-sustain_us)*RULES_V39['sustain_decay_db_per_second']/1_000_000
    return r['band_db']>=sustain-decay-3 and (views>=2 or rise>=4.5)


def _piano_slot(row, clock, bars, starts, gate, alignments):
    from accompaniment_plan_v310 import grid_slot, onset_slot

    raw = clock.tick(row['start_us'] / US)
    bar = bars[max(0, bisect_right(starts, raw) - 1)]
    aligned = alignments.get((row['id'], row['family']))
    if aligned is not None:
        proposed = aligned['start_tick']
        return proposed, onset_slot(gate, clock, row['start_us'], proposed, lead=True,
                                    bounds=(proposed, proposed + 1))
    proposed = grid_slot(bar, raw, GRID)
    return proposed, onset_slot(gate, clock, row['start_us'], proposed, lead=True,
                                bounds=(bar['start_tick'], bar['end_tick']))


def extract_keys(rows,clock,bars,timeline,accepted,*,precision_gate=None,picking_grids=None,guitar_slots=None,
                 piano_alignments=None, piano_restarts=()):
    """按源秒去除踏板重复观测，再投到实际小节网格。同一键只保留一次触键。"""
    starts = [b['start_tick'] for b in bars]
    last = {}
    events,decisions = [],[]
    for r in sorted(rows,key=lambda n:(n['start_us'],n['pitch'],n['id'])):
        p,f = r['pitch'],r['family']
        if not 21<=p<=108 or f not in ('piano','guitar','bass'):
            continue
        if f=='bass' and (p>55 or r['id'] not in accepted):
            continue
        if r['id'] not in accepted and (precision_gate is not None or not (
                len(r.get('views',()))>=2 and r.get('band_db',-120)>-90
                and r.get('contrast_db',0)>=2 and r.get('rise_db',0)>=2.5)):
            continue
        raw = clock.tick(r['start_us']/1e6)
        i = max(0,bisect_right(starts,raw)-1)
        slot = (guitar_slots or {}).get(r['id']) if f == 'guitar' else None
        if slot:
            i = max(0,bisect_right(starts,slot['start_tick'])-1)
        bar = bars[i]
        grid = (picking_grids or {}).get(bar['start_tick'],GRID) if f=='guitar' else GRID
        t = _slot(raw,bar,grid)
        if precision_gate is not None:
            from accompaniment_plan_v39 import onset_slot
            proposed = t
            if piano_alignments is not None and f in ('piano', 'bass'):
                proposed, t = _piano_slot(r, clock, bars, starts, precision_gate, piano_alignments)
            elif slot:
                from accompaniment_plan_v310 import onset_slot as fine_slot
                proposed = slot['start_tick']
                t = fine_slot(precision_gate,clock,slot['source_start_us'],proposed,grid=grid,lead=True,
                              bounds=(proposed,proposed+1))
            elif grid==60:
                from accompaniment_plan_v310 import grid_slot, onset_slot as fine_slot
                proposed = grid_slot(bar,raw,grid)
                t = fine_slot(precision_gate,clock,r['start_us'],proposed,grid=grid,lead=True,
                              bounds=(bar['start_tick'],bar['end_tick']))
            else:
                t = onset_slot(precision_gate,clock,r['start_us'],t,lead=True)
            if t is None:
                decisions.append(dict(reason='closed_gate',ref=r['id'],tick=proposed))
                continue
        if t<0 or t>=clock.total_ticks:
            continue
        end = min(clock.total_ticks,t+max(1,round((clock.tick(r['end_us']/1e6)-t)/grid))*grid)
        key = (f,p)
        prior = last.get(key)
        if prior and any(w['state']=='ambient_rest' and prior['tick']<w['start_tick']<t for w in timeline):
            prior = None
        strike = _strike if precision_gate is None else _strike_v39
        if prior and (prior['tick']==t or f=='piano' and r['id'] not in piano_restarts and not strike(r,prior)):
            stop = min([end]+[w['start_tick'] for w in timeline if w['state']=='ambient_rest'
                               and prior['tick']<w['start_tick']<=t])
            prior['end'] = max(prior['end'],stop)
            prior['end_us'] = max(prior['end_us'],r['end_us'])
            prior['continuations'].append(r['id'])
            if precision_gate is not None:
                prior['envelope'] = (min(r['start_us']+320_000,max(r['start_us'],r['end_us']-96_000)),
                                     r['sustain_db'])
            decisions.append(dict(reason='sustain',ref=r['id'],owner=prior['id'],tick=t))
            continue
        if not allowed(timeline,t,True):
            decisions.append(dict(reason='closed_gate',ref=r['id'],tick=t))
            continue
        event = dict(r,tick=t,end=end,continuations=[])
        events.append(event)
        last[key] = event
    return events,decisions


def _soften(pitch,singing):
    # 跨乐器移植允许改变八度，人声同度或相邻半音优先让到下方。
    if not any(abs(pitch-p)<=1 for p in singing):
        return pitch
    return pitch-12 if pitch>=63 else pitch+12


def _lead_ref(source, tick, pitch, origin, ref, measured_us=None, *, expected=None):
    from accompaniment_plan_v39 import lead_onset
    from polyphonic_ir_v3 import NON_PITCHED_FAMILIES
    if origin=='foreground':
        for phrase in source.accompaniment_v38['plan']['foreground_phrases']:
            for event in phrase['events']:
                if (event['id']==ref and event['start_tick']==tick and (pitch-event['pitch_midi'])%12==0
                        and event['independent_attack'] and (expected is None or expected==event['id'])):
                    return event['id']
    section = _inside(source.sections,tick)
    if section is None:
        return None
    for r in getattr(source,'polyphonic_ir',{}).get('lead_voice',()):
        if (r['section_id']!=section['section_id'] or not r.get('verified_attack')
                or r.get('is_drum') or r.get('percussive_artifact') or r.get('family') in NON_PITCHED_FAMILIES
                or (pitch-r['pitch_midi'])%12 or (expected is not None and expected!=r['event_id'])
                or measured_us is not None and abs(round(r['start_seconds']*US)-measured_us)>42_000):
            continue
        if lead_onset(source.gate,source.clock,source.actual_measure_timeline,section,r,verified=True)==tick:
            return r['event_id']
    return None


def verify_source_lead(source, note):
    """A lead-only exception must point to the corresponding verified source event."""
    ref = note.get('verified_lead_ref')
    if not note.get('source_lead') or not ref:
        return False
    origin,source_id = note['origin'],note['source_id']
    snapshot = source.accompaniment_v38
    measured_us = None
    if origin=='tail':
        measured_us = next((r['start_us'] for r in snapshot['plan']['tail_attacks']
                            if 'texture/'+'/'.join(map(str,r['ref']))==source_id),None)
    elif origin!='foreground':
        from accompaniment_plan_v39 import event_rows
        raw_id = next(iter(note.get('source_refs',())),None)
        if source_id.startswith('observation/') and source_id!='observation/'+str(raw_id):
            return False
        if source_id.startswith('action/') and not any('action/'+a['id']==source_id and
                a['realization_kind']=='source_picking' and raw_id in a['evidence_refs'] for a in source.guitar_actions_v38):
            return False
        measured_us = next((r['start_us'] for r in event_rows(snapshot,source.clock) if r['id']==raw_id),None)
    if origin!='foreground' and measured_us is None:
        return False
    return ref==_lead_ref(source,note['on_tick'],note['pitch_midi'],origin,source_id,measured_us,expected=ref)


def _transfer_observation(action, pitch, observations):
    if action['realization_kind']!='source_picking':
        return None
    matches = [observations[i] for i in action.get('evidence_refs',())
               if i in observations and (observations[i]['pitch']-pitch)%12==0]
    return min(matches,key=lambda r:(abs(r['pitch']-pitch),r['start_us'],r['id']),default=None)


def _guitar_source_id(event):
    prefix = 'guitar_note/' if event.get('projection_kind') == 'left_hand_legato' else 'action/'
    return prefix + event['id']


def _picking_evidence(shared):
    noisy = set(shared['replaced_noisy_ids'])
    observed = {r['observation_ref']: r for r in shared['guitar_onsets'] if r['observation_ref'] not in noisy}
    recovered = {r['id']: r for r in shared['recovery_events']}
    return observed, recovered


def _reattributed_refs(shared):
    return {ref for event in shared.get('recovery_events', ()) if event['origin'] == 'reattributed_obs'
            for ref in event['target_observation_refs']}


def _original_guitar_actions(actions):
    return [e for e in actions if piano_source_guitar_action(e)
            and all(piano_source_guitar_row(n) for n in e.get('note_sources', ()))]


def piano_source_guitar_action(event):
    patterns = {'transcribed_strum': ('TRANSCRIBED_STRUM', 'INST_PURE_STRUM'),
                'source_picking': ('SOURCE_PICKING',)}
    return (piano_source_guitar_row(event)
            and event.get('pattern_id') in patterns.get(event.get('realization_kind'), ()))


def piano_source_guitar_row(row):
    from default_guitar_song_plan_v28 import is_piano_adaptation

    return not is_piano_adaptation(row)


def _displaced_piano_refs(snapshot, actions):
    shared = snapshot['plan']
    if not uses_v312_plan(snapshot.get('version')):
        return _reattributed_refs(shared)
    projected = {n['source_recovery_ref'] for e in _original_guitar_actions(actions)
                 for n in e.get('note_sources', ()) if 'source_recovery_ref' in n}
    guitar_led = {b['measure'] for b in shared['bars'] if b['leader'] == 'guitar'}
    return {ref for e in shared['recovery_events'] if e['origin'] == 'reattributed_obs'
            and e['id'] in projected and e['measure'] in guitar_led for ref in e['target_observation_refs']}


def _piano_alignments(shared):
    return {(row['observation_ref'], row['family']): row for row in shared.get('bar_alignments', ())
            if row['family'] in ('piano', 'bass')}


def _piano_restarts(snapshot):
    return {r['id'] for r in snapshot.get('acoustic_v311', {}).get('same_pitch_restarts', ())
            if r['family'] == 'piano' and r['band_db'] > -82 and r['rise_db'] >= 1.2}


def verify_guitar_projection(snapshot, actions, gate, clock, *, guitar=None):
    """Check the piano's guitar inputs against the sealed attack and recovery tables."""
    from accompaniment_plan_v310 import onset_slot
    from accompaniment_plan_v311 import recording_bar_position
    portable = uses_v312_plan(snapshot.get('version'))
    if portable:
        from default_guitar_song_plan_v28 import source_pitch_matches

        if len(_original_guitar_actions(actions)) != len(actions):
            raise ValueError('协议 9 钢琴输入含有非原曲吉他动作')
    if guitar is not None:
        from piano_v2_source import guitar_source_actions
        if actions != guitar_source_actions(guitar, precise=True):
            raise ValueError('协议 8 钢琴投影与绑定的吉他演奏表不符')

    shared = snapshot['plan']
    observed, recovered = _picking_evidence(shared)
    edges = {r['id']: r for r in shared['legato_candidates'] if r['kind'] != 'pluck'}
    bars = shared['bars']
    starts = [bar['start_tick'] for bar in bars]
    slot_clock = SimpleNamespace(total_ticks=clock.total_ticks, seconds=clock.seconds,
                                 tick=lambda t: recording_bar_position(bars, starts, clock, round(t * US))[1])
    by_measure = {bar['measure']: bar for bar in bars}
    sounded, legato = {}, []
    action_ids, note_ids = set(), set()
    for event in actions:
        ident = event.get('id')
        pitches, strings, velocities = (event.get(k) for k in ('pitches', 'strings', 'velocities'))
        if (not isinstance(ident, str) or not ident or ident in action_ids
                or not all(isinstance(values, list) for values in (pitches, strings, velocities))
                or len(pitches) != len(velocities) or len(pitches) != len(strings)
                or any(type(s) is not int or not 1 <= s <= 6 for s in strings)
                or any(type(v) is not int or not 1 <= v <= 127 for v in velocities)
                or any(type(p) is not int or not 0 <= p <= 127 for p in pitches)):
            raise ValueError('协议 8 钢琴输入的吉他动作编号、弦号或力度无效')
        action_ids.add(ident)
        if event['realization_kind'] != 'source_picking':
            continue
        kind = event.get('projection_kind')
        sources = event.get('note_sources', ())
        t = event['start_tick']
        grid = event.get('picking_grid')
        if (kind not in ('right_hand_picking', 'left_hand_legato') or grid not in (60, 120) or not sources
                or len(sources) != len(strings) or len(set(strings)) != len(strings)
                or kind == 'left_hand_legato' and (len(sources) != 1 or sources[0].get('note_id') != ident)
                or [r['pitch_midi'] for r in sources] != event['pitches']):
            raise ValueError('协议 8 钢琴输入的吉他音符投影不完整')
        refs = []
        for n in sources:
            note_id = n.get('note_id')
            if not isinstance(note_id, str) or not note_id or note_id in note_ids:
                raise ValueError('协议 8 钢琴投影的吉他音符编号或弦位无效')
            note_ids.add(note_id)
            original, recovery = n.get('source_picking_ref'), n.get('source_recovery_ref')
            ref = recovery if recovery is not None else original
            row = recovered.get(recovery) if recovery is not None else observed.get(original)
            if (row is None or ref in sounded or row['start_tick'] != t
                    or not (source_pitch_matches(n, row['pitch']) if portable else row['pitch'] == n['pitch_midi'])
                    or recovery is not None and row['target_observation_refs'] != ([] if original is None else [original])):
                raise ValueError('协议 8 钢琴输入的吉他起音、音高或恢复引用不符')
            bar = by_measure[row['measure']]
            raw = row['source_start_us']
            limit = t + max(grid, round((row['end_tick']-t)/grid)*grid) if grid else t
            if (grid != bar['picking_grid'] or not t < n['end_tick'] <= limit
                    or (t-bar['start_tick']) % grid or onset_slot(
                        gate,slot_clock,raw if raw is not None else round(clock.seconds(t)*US),t,
                        grid=grid,lead=recovery is None,bounds=(t,t+1)) != t):
                raise ValueError('协议 8 钢琴输入的吉他音符越过细网格或休止门控')
            if kind == 'left_hand_legato':
                edge = edges.get(n.get('source_legato_ref'))
                if not edge or edge['to_ref'] != ref or edge['from_ref'] != event.get('source_legato_from_ref'):
                    raise ValueError('协议 8 钢琴输入的左手连音缺少声学证据')
                legato.append((edge['from_ref'], t))
            elif 'source_legato_ref' in n:
                raise ValueError('协议 8 钢琴输入的左手技巧重复绑定了右手拨弦')
            refs.append(ref)
            sounded[ref] = n
        if refs != event['evidence_refs']:
            raise ValueError('协议 8 钢琴输入的吉他音符来源与投影动作不符')
    if any(a not in sounded or sounded[a]['end_tick'] != target for a, target in legato):
        raise ValueError('协议 8 钢琴输入的左手连音没有相接的前音')


def _merge_transfer_repeats(notes, observations, gate, decisions, *, protocol=None):
    previous = {}
    removed = set()
    transfer = ('guitar_picking','guitar_strum','foreground_bass')
    for n in sorted(notes,key=lambda n:n['on_tick']):
        key = n['pitch_midi']
        t = n['on_tick']
        prior = previous.get(key)
        row = observations.get(next(iter(n['source_refs']),None))
        prev_row = observations.get(next(iter(prior['source_refs']),None)) if prior else None
        recorded_repluck = (uses_v310_plan(protocol) and prior and n['origin']==prior['origin']=='guitar_picking'
                            and n['source_id'].startswith('action/') and prior['source_id'].startswith('action/')
                            and n['source_id']!=prior['source_id'] and row and prev_row and row['id']!=prev_row['id'])
        if uses_v311_plan(protocol) and n.get('guitar_note_source'):
            recorded_repluck = True
        if (prior and row and prev_row and n['origin'] in transfer and not n.get('verified_lead_ref')
                and not recorded_repluck
                and n['section_id']==prior['section_id'] and 0<t-prior['on_tick']<=GRID
                and not any(prior['on_tick']<r['end_tick'] and r['start_tick']<=t for r in gate['rest_intervals'])
                and not _strike_v39(row,prev_row)):
            for k in ('written_end_tick','key_up_tick','source_end_tick'):
                prior[k] = max(prior[k],n[k])
            prior['source_refs'] = list(dict.fromkeys([*prior['source_refs'],*n['source_refs']]))
            decisions.append(dict(reason='transfer_sustain',tick=t,ref=row['id'],owner=prev_row['id']))
            removed.add(id(n))
        else:
            previous[key] = n
    return [n for n in notes if id(n) not in removed]


def vocal_strum_entry(source, ref, tick):
    """Identify a checked vocal sweep under the lyric tail of a pure-strum section."""
    section = _inside(source.pure_strum_sections,tick)
    if not section or not ref.startswith('action/'):
        return None
    ident = ref.split('/',1)[1]
    report = getattr(source,'instrumental_arrangement_v2',{})
    for r in report.get('vocal_strum_transitions',()):
        a,z = r['incoming']
        if (a<=tick<z and r['section_id']==section['section_id'] and ident in r['action_ids']
                and any(e['id']==ident and e['start_tick']==tick and e.get('pattern_id')=='TRANSCRIBED_STRUM'
                        for e in source.guitar_actions_v38)):
            return r['section_id']
    return None


def material(source,plan):
    """提取和移植均先得到完整音高序列。只为确实没有原奏路由的窗口保留模板。"""
    snap = source.accompaniment_v38
    shared = snap['plan']
    timeline = source.gate['timeline_v38']
    protocol = snap.get('version')
    precise = uses_precise_plan(protocol)
    fine = uses_v310_plan(protocol)
    from accompaniment_plan_v39 import event_rows, onset_slot, original_candidate
    bars = plan['bar_assignments']
    starts = [b['start_tick'] for b in bars]
    roles = {r['start_tick']:r for r in shared['bars']}
    pure = source.pure_strum_sections
    foreground = shared.get('foreground_phrases',())
    melody = [n for phrase in foreground for n in phrase['events']]
    actions = defaultdict(list)
    performed_refs = set()
    strum_windows = []
    guitar_actions = getattr(source,'guitar_actions_v38',())
    if uses_v312_plan(protocol):
        guitar_actions = _original_guitar_actions(guitar_actions)
    for e in guitar_actions:
        if e.get('pattern_id')!='INST_PURE_STRUM':
            actions[bisect_right(starts,e['start_tick'])-1].append(e)
            if precise and e.get('pitches'):
                if e['realization_kind']=='source_picking':
                    performed_refs.update(e.get('evidence_refs',()))
                elif e['realization_kind']=='transcribed_strum':
                    t = e['start_tick']
                    strum_windows.append(e.get('strum_window',(t,t+e['action_span_ticks'])))
    accepted = set(shared['attacks']) | set(shared.get('repeated_support',()))
    rows = event_rows(snap,source.clock)
    picking_grids = None
    if protocol==7:
        from accompaniment_plan_v310 import accepted_guitar
        guitar = {r['id']:r for r in accepted_guitar(snap,source.clock)}
        accepted.update(guitar)
        picking_grids = {a:b['picking_grid'] for a,b in roles.items()}
    guitar_slots = None
    piano_alignments = None
    piano_restarts = set()
    if uses_v311_plan(protocol):
        verify_guitar_projection(snap, guitar_actions, source.gate, source.clock,
                                guitar=getattr(source, 'guitar_performance_v311', None))
        guitar_slots, recovered = _picking_evidence(shared)
        reattributed = _displaced_piano_refs(snap, guitar_actions)
        rows = [r for r in rows if r['id'] not in reattributed]
        piano_alignments = _piano_alignments(shared)
        piano_restarts = _piano_restarts(snap)
        accepted.update(guitar_slots)
        picking_grids = {a:b['picking_grid'] for a,b in roles.items()}
        for event in guitar_actions:
            performed_refs.update(n['source_picking_ref'] for n in event.get('note_sources', ())
                                  if 'source_picking_ref' in n)
    if precise:
        piano_bars = {a for a,role in roles.items() if role['routes']['piano']['mode'] in ORIGINAL}
        if protocol==7:
            attacks = set(shared['attacks'])
            rows = [original_candidate(r,'piano',source.clock) or guitar.get(r['id'],r)
                    if r['id'] in attacks and starts[max(0,bisect_right(starts,r['start_tick'])-1)] in piano_bars
                    else guitar.get(r['id'],r) for r in rows]
        else:
            rows = [original_candidate(r,'piano',source.clock) or r if
                    starts[max(0,bisect_right(starts,r['start_tick'])-1)] in piano_bars else r for r in rows]
        sections = shared.get('effective_sections', ())
        soft = [a['end_tick'] for a,b in zip(sections,sections[1:])
                if a['end_tick']==b['start_tick'] and (a['kind']=='vocal')!=(b['kind']=='vocal')]
    key_rows = rows
    if fine:
        omitted_refs = set(_spacing_omissions(source))
        key_rows = [r for r in rows if r['family']!='guitar' or r['id'] not in omitted_refs
                    and (guitar_slots is None or r['id'] in guitar_slots)]
    keys,decisions = extract_keys(key_rows,source.clock,bars,timeline,accepted,
                                  precision_gate=source.gate if precise else None,picking_grids=picking_grids,
                                  guitar_slots=guitar_slots,piano_alignments=piano_alignments,piano_restarts=piano_restarts)
    observations = {r['id']:r for r in rows if r['id'] in accepted} if precise else {}
    if protocol==7:
        observations.update(guitar)
    local = defaultdict(list)
    for r in keys:
        local[bisect_right(starts,r['tick'])-1].append(r)
    tails = defaultdict(list)
    for r in shared.get('tail_attacks',()):
        t = round(r['start_tick']/GRID)*GRID
        if precise:
            t = onset_slot(source.gate,source.clock,r['start_us'],t,lead=True)
        if t is not None and 0<=t<source.score_end_tick:
            tails[bisect_right(starts,t)-1].append((t,r))
    notes = []
    claimed = set()
    chords = source.chords
    vocals = source.accepted_vocal_project['events']
    def add(b,t,end,p,origin,ref,velocity,*,role='original',lead=False,accent=False,refs=(),measured_us=None,
             entry=None,grid=GRID,guitar_source=None):
        if precise and ref.startswith('observation/') and not refs:
            refs = [int(ref.split('/',1)[1])]
        if precise and refs and refs[0] in claimed:
            return
        held = _inside(melody,t) if origin!='foreground' else None
        if held:
            if p>backing_limit(held,t):
                decisions.append(dict(reason='foreground_priority',tick=t,ref=ref))
                return
            # 让右手实际按住前景长音，低、中音在左手可达范围内延续。
            lead = accent = False
            velocity = min(velocity,62 if p<55 else 55)
            if p<55 and origin=='guitar_picking' and ref.startswith('observation/'):
                origin = 'foreground_bass'
        proof = None
        if precise and not held and (not allowed(timeline,t) or origin in ('foreground','independent_lead')):
            if measured_us is None and ref.startswith('observation/'):
                observed = observations.get(int(ref.split('/',1)[1]))
                measured_us = observed['start_us'] if observed else None
            if measured_us is not None or origin=='foreground':
                proof = _lead_ref(source,t,p,origin,ref,measured_us)
        source_lead = bool(proof) if precise else lead
        if not allowed(timeline,t,source_lead) or (_inside(pure,t) and not entry):
            return
        sec = _inside(source.sections,t)
        if sec and not entry:
            if not _inside(source.gate['allowed_onset_intervals'],t):
                return
            if not source_lead and not _inside(source.gate.get('texture_onset_intervals',()),t):
                return
        c = _inside(chords,t)
        if c and c.get('rest'):
            return
        z = min(source.score_end_tick,end)
        z = min([z]+[r['start_tick'] for r in source.gate['rest_intervals'] if t<r['start_tick']<z])
        if z-t<grid:
            return
        hand = 'right' if not held and (lead or p>=55) else 'left'
        notes.append(dict(on_tick=t,written_end_tick=z,key_up_tick=z,pitch_midi=p,hand=hand,
             measure=b['measure'],section_id=sec['section_id'] if sec else b['section_id'],
             chord_id=c['chord_id'] if c else None,role=role,voice_role=role,velocity=velocity,
             melody_accent=accent,origin=origin,source_id=ref,source_pitch_midi=p,source_end_tick=z,
             source_refs=list(refs),source_lead=source_lead,protected_melody=lead or source_lead))
        if proof:
            notes[-1]['verified_lead_ref'] = proof
        if entry:
            notes[-1]['vocal_strum_entry'] = entry
        if guitar_source:
            notes[-1]['guitar_note_source'] = guitar_source
        if precise and refs:
            claimed.add(refs[0])
        if held:
            notes[-1].update(under_foreground=held['id'],backing_ceiling=backing_limit(held,t))

    def add_projection(b, event, original, *, reattributed_only=False):
        t, z = event['start_tick'], b['end_tick']
        if any(r['tick'] == t for r in original):
            return
        for n, velocity in zip(event['note_sources'], event['velocities']):
            obs = n.get('source_picking_ref')
            if reattributed_only and obs not in reattributed:
                continue
            p = n['pitch_midi']
            if any(r['pitch'] == p and r['tick'] < t < r['end'] for r in original):
                continue
            finish = min((r['tick'] for r in original if r['pitch'] == p and r['tick'] > t), default=z)
            ref = n.get('source_recovery_ref')
            raw = recovered.get(ref) if ref is not None else guitar_slots.get(obs)
            add(b,t,min(z,finish,n['end_tick']),p,'guitar_picking',_guitar_source_id(event),
                min(88,max(50,velocity)),role='transfer',grid=event['picking_grid'],
                refs=[] if obs is None else [obs], measured_us=raw['source_start_us'], guitar_source=n)

    unison = 0
    for i,b in enumerate(bars):
        a,z = b['start_tick'],b['end_tick']
        route = roles.get(a,{})
        channel = _channel(route,actions[i],protocol=protocol)
        if precise and not channel and route.get('leader')=='piano' and any(r['family']=='piano' for r in local[i]):
            channel = 'piano_original'
        if (protocol==6 and channel=='piano_original'
                and any(r['start_tick']<z and a<r['end_tick'] for r in shared.get('harmonic_activity',()))):
            # A few surviving labelled keys cannot represent an entire recovered sweep rhythm.
            strokes = {e['start_tick'] for e in actions[i] if e['realization_kind']=='transcribed_strum' and e.get('pitches')}
            keys_here = {r['tick'] for r in local[i] if r['family']=='piano'}
            if len(strokes)>=3 and 2*len(keys_here)<=len(strokes):
                channel = 'guitar_strum'
        if tails[i] and channel!='piano_original':
            channel = channel or 'guitar_picking'
        if channel:
            b.update(source_channel=channel,pattern_id=channel.upper())
        if channel=='piano_original':
            independent = set(route.get('routes',{}).get('piano',{}).get('independent_lead',()))
            for r in local[i]:
                if r['family'] not in ('piano','bass'):
                    continue
                t,p = r['tick'],r['pitch']
                lead = not _inside(melody,t) and p>=60 and p==max(n['pitch'] for n in local[i] if n['tick']==t and n['family'] in ('piano','bass'))
                velocity = round(58+min(16,max(0,r.get('rise_db',0)*1.2))+6*b['energy'])
                singing = [n for n in vocals if n['pitch_midi'] is not None and
                           n['start_tick']<=t<n['start_tick']+n['duration_ticks']]
                if any(abs(p-n['pitch_midi'])<=1 for n in singing):
                    velocity -= 6
                if lead:
                    unison = unison+1 if any(p==n['pitch_midi'] and t==n['start_tick'] for n in singing) else 0
                    if unison>=3 and p>=65 and not any(n['tick']==t and n['pitch']==p-12 for n in local[i]):
                        decisions.append(dict(reason='vocal_unison',tick=t,ref=r['id'],before=p,after=p-12))
                        p-=12
                        unison=0
                add(b,t,r['end'],p,channel,'observation/'+str(r['id']),velocity,
                    lead=lead,refs=[r['id'],*r['continuations']])
            if uses_v311_plan(protocol):
                original = [r for r in local[i] if r['family'] in ('piano', 'bass')]
                for event in actions[i]:
                    if event.get('projection_kind'):
                        add_projection(b, event, original, reattributed_only=True)
            if route['routes']['piano']['mode']=='original_plus_lead' and independent:
                observed = event_rows(snap,source.clock) if precise else snap['observations']['events']
                for r in observed:
                    if (r['id'] not in independent or r['id'] not in accepted or r['pitch']<60
                            or uses_v311_plan(protocol) and r['id'] in reattributed
                            or r['family'] in ('bass','piano') or r['rise_db']<3 or r['contrast_db']<3):
                        continue
                    t = _slot(source.clock.tick(r['start_us']/1e6),b)
                    if precise:
                        t = onset_slot(source.gate,source.clock,r['start_us'],t,lead=True,bounds=(a,z))
                    if (t is None or not a<=t<z or _inside(melody,t) or any(
                            n['pitch_midi'] is not None and n['start_tick']<=t<n['start_tick']+n['duration_ticks']
                            for n in vocals)):
                        continue
                    # 八度叠音可能在原奏上方或下方。三倍频只可能高于基音。
                    duplicate = next((n for n in local[i] if n['family']=='piano' and n['tick']==t
                                      and ((r['pitch']-n['pitch'])%12==0 or r['pitch']-n['pitch']==19)),None)
                    if duplicate:
                        decisions.append(dict(reason='lead_overlap',tick=t,ref=r['id'],owner=duplicate['id']))
                        continue
                    end = min(z,t+max(GRID,round((source.clock.tick(r['end_us']/1e6)-t)/GRID)*GRID))
                    add(b,t,end,r['pitch'],'independent_lead','observation/'+str(r['id']),78,lead=True)
        elif channel:
            # 已有逐声下扫和上挑时按实录动作取音，不在同一时格再叠一层模型猜测。
            grouped = defaultdict(list)
            for r in local[i]:
                if r['family']=='guitar' and r['id'] not in performed_refs:
                    grouped[r['tick']].append(r)
            picking = [e for e in actions[i] if e.get('projection_kind')]
            performed = {e['start_tick']:e for e in actions[i] if e.get('pitches') and not e.get('projection_kind')}
            if uses_v311_plan(protocol):
                # A measured piano strike owns its position even in a guitar-led bar.
                original = [r for r in local[i] if r['family'] == 'piano']
                for r in original:
                    add(b,r['tick'],r['end'],r['pitch'],'piano_original','observation/'+str(r['id']),70,
                        refs=[r['id'],*r['continuations']])
                piano_ticks = {r['tick'] for r in original}
                projected = {e['start_tick'] for e in picking}
                grouped = {t: g for t, g in grouped.items() if t not in projected and t not in piano_ticks}
                performed = {t: e for t, e in performed.items() if t not in piano_ticks}
                for event in picking:
                    add_projection(b, event, original)
            ticks = sorted(set(grouped)|set(performed))
            stroke_times = [t for t,e in performed.items() if e['realization_kind']=='transcribed_strum']
            for t in ticks:
                event = performed.get(t)
                entry = None
                grid = GRID
                if event:
                    ps = sorted(set(event['pitches']))
                    stroke = event['realization_kind']=='transcribed_strum'
                    if fine and not stroke:
                        grid = _action_grid(event,snap,source.actual_measure_timeline[b['measure']-1])
                    end = min(z,t+max(grid,event['action_span_ticks']))
                    ref = 'action/'+str(event['id'])
                    strength = max(event.get('velocities') or [65])
                    if precise and stroke:
                        entry = vocal_strum_entry(source,ref,t)
                else:
                    # 同一小节可同时有器乐和演唱。只用本段内的实奏替代本段候选，
                    # 避免前半小节有拨弦动作就把后半小节的真实起音一起丢掉。
                    group = grouped[t]
                    if precise:
                        if any(x<=t<y for x,y in strum_windows):
                            continue
                        group = [r for r in group if not any(_covers_attack(e,r) for e in performed.values())]
                        if not group:
                            continue
                    else:
                        section = _inside(source.sections,t)
                        if any(_inside(source.sections,x) is section and
                               (section is None or x<=t<x+r['action_span_ticks']) for x,r in performed.items()):
                            continue
                    ps = sorted(set(n['pitch'] for n in group))
                    local_channel = _channel(route,actions[i],protocol=protocol,tick=t) if fine else channel
                    stroke = local_channel=='guitar_strum' and len(ps)>=2
                    if fine and not stroke:
                        grid = route.get('picking_grid',GRID)
                    end = min(z,max(n['end'] for n in group))
                    ref = 'observation/'+str(group[0]['id'])
                    strength = 65
                singing = [n['pitch_midi'] for n in vocals if n['pitch_midi'] is not None
                           and n['start_tick']<=t<n['start_tick']+n['duration_ticks']]
                held = _inside(melody,t)
                if held and held['end_tick']-held['start_tick']>480 and not event:
                    # 原始多音簇在前景下按分解移植。强拍取实际低音，弱拍选中声部，
                    # 不用密集双音盖住持续旋律，也不把低音全部折到高八度。
                    lower = [p for p in ps if p<=backing_limit(held,t)]
                    if not lower:
                        continue
                    p = lower[0] if (t-a)%480==0 else lower[-1]
                    selected = [(p,p<53)]
                    stroke = False
                elif stroke:
                    # 演唱扫弦的密集反拍移植成节奏骨架。器乐纯扫弦另按原动作逐个交接。
                    if ((t-a)%240 and len(stroke_times)>(z-a)//240
                            and any(0<t-u<=120 for u in stroke_times) and any(0<u-t<=120 for u in stroke_times)
                            and event and not event.get('strong',False)):
                        decisions.append(dict(reason='weak_sweep',tick=t,ref=ref))
                        continue
                    # 强拍取低音与上声部，密集反拍只弹轻双音或单音。
                    top = sorted({p if p<=76 else p-12 for p in ps if p>=53})[-2:] or [ps[-1]+12]
                    if singing and (t-a)%240:
                        top = top[:1]
                    selected = [(_soften(p,singing),False) for p in top]
                    if ps[0]<53 and (t-a)%480==0:
                        selected.append((ps[0],True))
                else:
                    selected = [(p if p<53 else _soften(p,singing),p<53) for p in ps[:1]+(ps[-1:] if len(ps)>1 else [])]
                for p,bass in selected:
                    observed = None
                    if not event:
                        matches = [r for r in group if (r['pitch']-p)%12==0]
                        if not matches:
                            continue
                        observed = matches[0]
                        ref = 'observation/'+str(observed['id'])
                    elif precise:
                        observed = _transfer_observation(event,p,observations)
                    proof = dict(refs=[observed['id']],measured_us=observed['start_us']) if precise and observed else {}
                    add(b,t,end,p,'guitar_strum' if stroke else 'guitar_picking',ref,
                        max(50,min(88,strength-4*bool(singing))),role='transfer',
                        lead=not precise and not bass and not allowed(timeline,t),entry=entry,grid=grid,**proof)
        if precise and not uses_v311_plan(protocol) and channel=='guitar_picking':
            # A bar may change instrument on any beat. An independent measured key
            # still has a place when the guitar owns the bar's accompaniment pattern.
            piano = [r for r in local[i] if r['family']=='piano' and r['pitch']>=55 and len(set(r['views']))>=3
                     and r['rise_db']>=3.5 and r['contrast_db']>=4.5 and r['band_db']>-80]
            if len({r['tick'] for r in piano})>=2:
                occupied = {(n['on_tick'],n['pitch_midi']) for n in notes}
                priority = {}
                for r in piano:
                    t,p = r['tick'],r['pitch']
                    if ((t,p) not in occupied and any(abs(t-edge)<=480 for edge in soft)
                            and (t not in priority or p>priority[t]['pitch'])):
                        priority[t] = r
                for t,r in sorted(priority.items()):
                    add(b,t,r['end'],r['pitch'],'piano_original','observation/'+str(r['id']),70,
                        lead=True,refs=[r['id'],*r['continuations']])
        if tails[i]:
            for t,r in tails[i]:
                if any(n['on_tick']==t and n['hand']=='right' for n in notes):
                    continue
                p = min(r['pitches'],key=lambda p:abs(p-64))
                while p<55:
                    p+=12
                while p>76:
                    p-=12
                add(b,t,min(z,t+240),p,'tail','texture/'+'/'.join(map(str,r['ref'])),
                    max(48,round(58-8*(t-a)/(z-a))),role='transfer',lead=True,measured_us=r.get('start_us'))
    for phrase in foreground:
        for n in phrase['events']:
            t = n['start_tick']
            b = bars[bisect_right(starts,t)-1]
            add(b,t,n['end_tick'],n['pitch_midi'],'foreground',n['id'],87,role='melody',lead=True,accent=True)
    # 综合改编区可能没有单一主导乐器。逐格补上有实际起音的低声部，
    # 已取到原奏的时格不再叠加。短前景仍只留半拍一次的低音。
    if melody:
        occupied = {m['on_tick'] for m in notes if m.get('under_foreground')}
        last = -10000
        for r in keys:
            t = r['tick']
            held = _inside(melody,t)
            if (not held or t in occupied or r['pitch']>backing_limit(held,t)
                    or precise and r['family']=='guitar' and (r['id'] in performed_refs or any(x<=t<y for x,y in strum_windows))):
                continue
            if held['end_tick']-held['start_tick']<=480 and t-last<240:
                continue
            bar = bars[bisect_right(starts,t)-1]
            if bar.get('source_channel')=='piano_original' and r['family']=='guitar':
                continue
            origin = ('foreground_bass' if r['pitch']<55 else
                      'piano_original' if r['family']=='piano' else 'guitar_picking')
            grid = (picking_grids or {}).get(bar['start_tick'],GRID) if r['family']=='guitar' else GRID
            add(bar,t,min(t+240,r['end']),r['pitch'],origin,'observation/'+str(r['id']),54,role='transfer',
                refs=[r['id']] if precise else (),grid=grid)
            occupied.add(t)
            last = t
    # 在独立高音到来前预留移掌时间。仅削减移植的右手伴奏，不动原钢琴触键。
    for phrase in foreground:
        start = phrase['start_tick']
        for n in notes[:]:
            if (n['hand']=='right' and n.get('origin') in ('guitar_picking','guitar_strum')
                    and 0<source.clock.seconds(start)-source.clock.seconds(n['on_tick'])<.47
                    and abs(n['pitch_midi']-phrase['events'][0]['pitch_midi'])>=8):
                notes.remove(n)
                decisions.append(dict(reason='prepare_foreground',tick=n['on_tick'],ref=n['source_id']))
    if precise:
        notes = _merge_transfer_repeats(notes,observations,source.gate,decisions,protocol=protocol)
    return notes,decisions


def _covers_attack(action, row):
    t = action['start_tick']
    if t==row['tick']:
        return True
    if action['realization_kind']=='source_picking':
        return row['id'] in action.get('evidence_refs', ())
    strings = action.get('strings', ())
    sweep_span = 4*max((abs(s-strings[0]) for s in strings),default=0)
    return t<row['tick']<=t+sweep_span and row['pitch'] in action.get('pitches', ())


def _order(n):
    return n['on_tick'],n['hand'],n['pitch_midi'],n['id']


def _primary(n):
    return (n.get('origin')=='foreground' or n.get('protected_melody')
            or n['voice_role']=='melody' or n.get('melody_accent'))


def _melody_rank(n):
    return n.get('origin')=='foreground',bool(n.get('melody_accent')),n['pitch_midi'],n['velocity']


def _principal(rows):
    return max((n for n in rows if _primary(n)),key=_melody_rank,default=None)


def _priority(n):
    return (bool(_primary(n)),bool(n.get('sweep')),n.get('strong',False),n['velocity'],n['pitch_midi'])


def _summary(group):
    return [dict(id=n['id'],pitch=n['pitch_midi'],hand=n['hand'],source=n.get('source_id'),
                 tick=n['on_tick'],end=n['written_end_tick']) for n in group]


def _change(log,level,before,after,reason):
    n = before[0]
    log.append(dict(step=level,action=LEVELS[level-1],measure=n['measure'],
                    problem=dict(tick=n['on_tick'],code=reason),before=_summary(before),after=_summary(after)))


@lru_cache(maxsize=4096)
def _hands(hand,pitches):
    if not pitches:
        return [(None,(),0.)]
    if len(pitches)>(3 if hand=='left' else 4) or pitches[-1]-pitches[0]>10:
        return []
    notes = [dict(on_tick=0,pitch_midi=p) for p in pitches]
    try:
        rows,_ = _options(list(range(len(notes))),notes,hand,get_profile(RULES['profile']),0)
    except FingeringError:
        return []
    return [(palm,tuple(f for _,f in shape),cost) for shape,palm,cost,_ in rows]


def _shapes(group,redistribute):
    # 分界点两侧各是一只手。逐一检验键面距离、指对、键数和低区混浊。
    pitches = tuple(n['pitch_midi'] for n in group)
    if len(set(pitches))!=len(pitches) or len(group)>7 or not 21<=pitches[0]<=pitches[-1]<=108:
        return
    low = [p for p in pitches if p<48]
    if len(set(p%12 for p in low))>=3 or any((q-p)%12 and (p<36 or q-p<7)
                                             for i,p in enumerate(low) for q in low[i+1:]):
        return
    principal = _principal(group)
    for split in range(max(0,len(group)-4),min(3,len(group))+1):
        hands = ('left',)*split+('right',)*(len(group)-split)
        changes = sum(h!=n['hand'] for h,n in zip(hands,group))
        if changes and not redistribute:
            continue
        if any(h!='right' and n is principal or n.get('sweep') and h!=n['hand'] or
               (n['voice_role']=='bass' or n.get('under_foreground')) and h!='left' for h,n in zip(hands,group)):
            continue
        if any(dist(contact(l),contact(r))<25 for l in group[:split] for r in group[split:]):
            continue
        for left,right in product(_hands('left',pitches[:split]),_hands('right',pitches[split:])):
            yield split,left,right,changes


def _variants(rows,level):
    if level<=2:
        yield rows
        return
    principal = _principal(rows)
    if level==3:
        # 只移动一条声部。合到同键时保留优先声部的来源和时值。
        for i,n in enumerate(rows):
            if n.get('sweep') and n['voice_role']=='bass':
                continue
            for delta in (-12,12,-24,24):
                pitch = n['pitch_midi']+delta
                if n.get('origin')=='foreground' and any((pitch-q)*(n['pitch_midi']-q)<=0
                                                       for q in n.get('contour_neighbors',())):
                    continue
                lo,hi = (21,108) if principal is n and len(rows)==1 else (28,96)
                if not lo<=pitch<=min(hi,n.get('backing_ceiling',hi)):
                    continue
                other = rows[:i]+rows[i+1:]
                if n is principal and any(m['pitch_midi']>pitch for m in other):
                    continue
                if principal and n is not principal and pitch>principal['pitch_midi']:
                    continue
                same = next((m for m in other if m['pitch_midi']==pitch),None)
                if same and (n.get('sweep') or same.get('sweep')):
                    continue
                if same and (same is principal or n is not principal and _priority(same)>=_priority(n)):
                    yield other
                else:
                    trial = [m for m in other if m is not same]+[dict(n,pitch_midi=pitch)]
                    yield sorted(trial,key=lambda x:x['pitch_midi'])
        return
    # 逐步退让次声部，保留最重要的主音。前景或重音可能低于其他装饰音。
    top = principal or rows[-1]
    bottom = rows[0]
    retained = rows[:]
    for n in sorted(rows,key=_priority):
        if n is top or n is bottom and n['pitch_midi']<55:
            continue
        retained.remove(n)
        yield retained[:]
    if len(retained)>1 and bottom is not top and bottom in retained:
        retained.remove(bottom)
        yield retained
    if len(retained)==1 and len(rows)>1:
        yield from _variants(retained,3)
    if principal and not principal.get('sweep'):
        # 极快的跨音区切换可能连上下两个八度都不可达。只在其余声部已退让、
        # 常规八度也失败时试同音级的其他键。仍要求符合前景旋律方向和实际换位时间。
        old = principal['pitch_midi']
        for step in range(36,88,12):
            for pitch in (old-step,old+step):
                if 21<=pitch<=108 and not any((pitch-q)*(old-q)<=0 for q in principal.get('contour_neighbors',())):
                    yield [dict(principal,pitch_midi=pitch)]


def _motions(previous,hand,shape,tick,clock):
    palm,_,cost = shape
    if palm is None:
        return previous,0.
    if previous:
        old,at = previous[:2]
        travel = abs(old-palm)
        gap = clock.seconds(tick)-clock.seconds(at)
        if minimum_move_ms(travel,len(shape[1]))+16>gap*1000:
            return None
        cost += travel/52
    return (palm,tick),cost


def _guitar_transfer(note):
    return (not note.get('sweep') and note.get('origin') in ('guitar_picking', 'guitar_strum', 'foreground_bass'))


def _extend(paths,rows,tick,clock,level,*,protect_original=False):
    best = {}
    original_pitches = {n['id']:n['pitch_midi'] for n in rows}
    for group in _variants(rows,level):
        for split,left,right,changes in _shapes(group,level>1):
            digits = left[1]+right[1]
            edit = changes*2+10*(len(rows)-len(group))
            if level>=3:
                original = {n['id']:n['pitch_midi'] for n in rows}
                edit += ordered_total(abs(n['pitch_midi']-original[n['id']])*(2 if _primary(n) else .25) for n in group)
                edit += 1000*sum((n['pitch_midi']-q)*(original[n['id']]-q)<=0
                                 for n in group for q in n.get('contour_neighbors',()))
            for cost,L,R,path in paths:
                if protect_original:
                    protected_left = L[2] if L and tick - L[1] < GRID else ()
                    protected_right = R[2] if R and tick - R[1] < GRID else ()
                    if any(_guitar_transfer(n) and ((protected_left if i < split else protected_right)
                            or original_pitches[n['id']] in protected_left or original_pitches[n['id']] in protected_right
                            or n['pitch_midi'] in protected_left or n['pitch_midi'] in protected_right)
                           for i, n in enumerate(group)):
                        continue
                l = _motions(L,'left',left,tick,clock)
                if l is None:
                    continue
                r = _motions(R,'right',right,tick,clock)
                if r is None:
                    continue
                key = l[0],r[0]
                if protect_original:
                    key = tuple((move[0][:2] + (tuple(n['pitch_midi'] for n in keys if n.get('origin') == 'piano_original'),)
                                 if keys else move[0]) for move, keys in ((l, group[:split]), (r, group[split:])))
                total = cost+edit+l[1]+r[1]
                if key not in best or total<best[key][0]:
                    best[key] = (total,*key,(path,group,split,digits,level,rows))
        if level==4 and best:
            break
    return sorted(best.values(),key=lambda item:item[0])[:20]


def _deduplicate(group,log):
    by_pitch = {}
    for n in sorted(group,key=lambda n:(bool(_primary(n)),_melody_rank(n)[:2],_priority(n))):
        by_pitch[n['pitch_midi']] = n
    rows = sorted(by_pitch.values(),key=lambda n:n['pitch_midi'])
    if len(rows)!=len(group):
        _change(log,1,group,rows,'same_key')
    return rows


def _octaves(rows):
    # 单手不可达的多条主声部，按音级只留优先级最高的一条。真实低音仍独立处理。
    voices = {}
    for n in sorted((n for n in rows if _primary(n)),key=_melody_rank):
        voices[n['pitch_midi']%12] = n
    selected = list(voices.values())
    for n in rows:
        if _primary(n):
            continue
        if n!=rows[0] and n!=rows[-1] and any(
                (q['pitch_midi']-n['pitch_midi'])%12==0 for q in selected+[rows[-1]]):
            continue
        selected.append(n)
    return sorted(selected,key=lambda n:n['pitch_midi'])


def allocate(notes,clock,*,protect_original=False):
    """先完整取音，再逐时格联合搜索分手和手掌路径。保留每个候选手位的可达前驱。"""
    paths = [(0.,None,None,None)]
    log = []
    ordered = sorted((dict(n) for n in notes),key=_order)
    melody = [n for n in ordered if _primary(n) and n.get('origin') in ('piano_original','foreground','independent_lead')]
    for x,y in zip(melody,melody[1:]):
        if (x.get('section_id')==y.get('section_id') and 0<y['on_tick']-x['on_tick']<=1920
                and 0<abs(x['pitch_midi']-y['pitch_midi'])<=7):
            x.setdefault('contour_neighbors',[]).append(y['pitch_midi'])
            y.setdefault('contour_neighbors',[]).append(x['pitch_midi'])
    groups = [(t,list(g)) for t,g in groupby(ordered,key=lambda n:n['on_tick'])]
    history = []
    i = 0
    while i<len(groups):
        tick,raw = groups[i]
        rows = _deduplicate(raw,log)
        following = _extend(paths,rows,tick,clock,1,protect_original=protect_original)
        if not following:
            reduced = _octaves(rows)
            if len(reduced)<len(rows):
                _change(log,1,rows,reduced,'duplicate_octave')
                rows = reduced
            for level in (2,3,4):
                following = _extend(paths,rows,tick,clock,level,protect_original=protect_original)
                if following:
                    break
        if not following:
            if protect_original and any(_guitar_transfer(n) for n in rows):
                kept = [n for n in rows if not _guitar_transfer(n)]
                _change(log,5,rows,kept,'protect_original_key_duration')
                if kept:
                    groups[i] = (tick, kept)
                else:
                    groups.pop(i)
                continue
            # 比较冲突起音及之前一小段的非旋律负荷。先撤最弱一组，再从其前驱重新求解。
            optional = [j for j in range(max(0,i-4),i+1)
                        if clock.seconds(tick)-clock.seconds(groups[j][0])<=.55
                        and all(not _primary(n) and not n.get('sweep')
                                and (not protect_original or n.get('origin') != 'piano_original') for n in groups[j][1])]
            if not optional:
                raise ValueError(f'钢琴主旋律或已确认扫弦没有可达手位 {tick}')
            omit = min(optional,key=lambda j:(max(_priority(n) for n in groups[j][1]),-j))
            removed = groups.pop(omit)[1]
            _change(log,5,removed,[],'no_reachable_position')
            if omit<i:
                paths = history[omit]
                history = history[:omit]
                i = omit
            continue
        history.append(paths)
        paths = following
        i += 1
    trace = paths[0][-1]
    assigned = []
    while trace:
        trace,group,split,digits,level,before = trace
        new = [dict(n,hand='left' if i<split else 'right',fixed_finger=f)
               for i,(n,f) in enumerate(zip(group,digits))]
        if _summary(before)!=_summary(new):
            _change(log,level,before,new,'span_or_movement')
        for n in new:
            n.pop('contour_neighbors',None)
        assigned.extend(new)
    log.sort(key=lambda r:(r['problem']['tick'],r['step']))
    return sorted(assigned,key=_order),log


def _release(notes,clock,*,protect_original=False):
    """踏板可跨过松键时刻。手掌移动和同键回弹均从实按终点开始计时。"""
    groups = {}
    for hand in ('left','right'):
        by_time = [(t,list(g)) for t,g in groupby((n for n in notes if n['hand']==hand),key=lambda n:n['on_tick'])]
        for t,chord in by_time:
            pitches = tuple(n['pitch_midi'] for n in chord)
            fingers = tuple(n['fixed_finger'] for n in chord)
            palm = next(x for x,f,_ in _hands(hand,pitches) if f==fingers)
            groups[hand,t] = palm
            end = max(n['written_end_tick'] for n in chord)
            for n in chord:
                if not n.get('sweep'):
                    n['written_end_tick'] = end
        for (t,chord),(u,nxt) in zip(by_time,by_time[1:]):
            travel = abs(groups[hand,t]-groups[hand,u])
            gap = max(.043,minimum_move_ms(travel,len(nxt))/1000+.002)
            release = floor(clock.tick(clock.seconds(u)-gap))
            for n in chord:
                n['key_up_tick'] = max(t+1,min(n['key_up_tick'],release))
                if not n.get('sweep'):
                    written_limit = max(u, t + GRID) if protect_original and n.get('origin') == 'piano_original' else u
                    n['written_end_tick'] = min(n['written_end_tick'],written_limit)
    live = []
    for t,group in groupby(notes,key=lambda n:n['on_tick']):
        group = list(group)
        for n in live:
            for m in group:
                same = m['pitch_midi']==n['pitch_midi']
                crossed = (n['pitch_midi']>m['pitch_midi'])==(n['hand']=='left')
                if same or (m['hand']!=n['hand'] and (crossed or dist(contact(n),contact(m))<25)):
                    limit = floor(clock.tick(clock.seconds(t)-RULES['release_gap'])) if same else t
                    n['key_up_tick'] = max(n['on_tick']+1,min(n['key_up_tick'],limit))
        live = [n for n in live if n['key_up_tick']>t]+group
        right = [n for n in group if n['hand']=='right']
        if len(right)>1:
            high = max(50,max(n['velocity'] for n in right))
            for n in right:
                n['velocity'] = high if n is right[-1] else high-10


def _pedal(source,played,plan):
    from piano_v2_arrange import _pedal_chords
    bands = _pedal_chords(source,plan['bar_assignments'])
    dry = []
    while True:
        pedal = plan_pedal(played,bands,source.clock,gate=source.gate,rest_intervals=dry)
        report = validate_playability(played,source.clock,pedal=pedal,profile=RULES['profile'],
                    chords=source.chords,gate=source.gate,actual_measure_timeline=source.actual_measure_timeline)
        mud = check_bass_mud(simulate_sounding_spans(played,pedal,source.clock),source.chords)
        if report['valid'] and not mud:
            return pedal,report,dry
        failed = set(e['tick'] for e in report['errors'])
        failed.update(round(source.clock.tick(e['seconds'])) for e in mud)
        extra = [c for c in bands if c not in dry and any(c['start_tick']<=t<=c['end_tick'] for t in failed)]
        if not extra:
            raise ValueError(('钢琴演奏物理复核未通过',report['errors'][:3],mud[:3]))
        dry.extend(extra)


def solve(source,notes,plan,decisions):
    from piano_v2_arrange import PianoArrangement
    from piano_v2_form import main_vocals
    from piano_v2_voicing import vocal_overlap
    original = [dict(n) for n in notes if n.get('origin')]
    protect_original = uses_v311_plan(source.accompaniment_v38.get('version'))
    assigned,log = allocate(notes,source.clock,protect_original=protect_original)
    _release(assigned,source.clock,protect_original=protect_original)
    played = solve_fingering(assigned,source.clock,profile=RULES['profile'])
    pedal,report,dry = _pedal(source,played,plan)
    report['vocal_overlap'] = vocal_overlap(played,main_vocals(source),source.actual_measure_timeline)
    rules = _rules(source.accompaniment_v38)
    plan[KEY] = sealed(rules=rules,original=original,changes=log,
                       dry_windows=[[c['start_tick'],c['end_tick']] for c in dry],
                       plan_digest=source.accompaniment_v38['plan']['digest'],
                       decisions_digest=_digest(decisions),performance_digest=_digest([played,pedal]))
    return PianoArrangement(source.song,dict(source.binding),source.score_end_tick,played,pedal,plan,report,log,list(decisions))


def _rules(snapshot):
    return {6:RULES_V39,7:RULES_V310,8:RULES_V311,9:RULES_V311}.get(snapshot.get('version'),RULES)


def _observation_grid(snapshot,bar):
    if 'picking_grid' in bar:
        return bar['picking_grid']
    return next((b['picking_grid'] for b in snapshot['plan'].get('bars',())
                 if b['start_tick']==bar['start_tick']),GRID)


def _action_grid(action,snapshot,bar):
    return action.get('picking_grid',_observation_grid(snapshot,bar))


def _spacing_omissions(source):
    return source.binding.get('protocol_material',{}).get('metadata',{}).get('picking_spacing_omitted_refs', ())


def source_note_grid(source,n):
    snap = source.accompaniment_v38
    if not uses_v310_plan(snap.get('version')) or n.get('origin') not in ('guitar_picking','foreground_bass'):
        return GRID
    ref = n['source_id']
    bar = source.actual_measure_timeline[n['measure']-1]
    if ref.startswith(('action/','guitar_note/')):
        return next((_action_grid(r,snap,bar) for r in source.guitar_actions_v38
                     if _guitar_source_id(r)==ref and r['realization_kind']=='source_picking'),GRID)
    ident = next(iter(n.get('source_refs', ())),None)
    if ident in snap['plan'].get('guitar_attacks', ()) or ident in snap['plan'].get('repeated_support', ()):
        return _observation_grid(snap,bar)
    return GRID


def verify_source_note(source,n):
    """独立核对例外音的种类、实测来源、音高类别与记谱格。"""
    snap = source.accompaniment_v38
    protocol = snap.get('version')
    precise = uses_precise_plan(protocol)
    t,p = n['on_tick'],n['pitch_midi']
    ref,channel = n['source_id'],n['origin']
    guitar_actions = getattr(source, 'guitar_actions_v38', ())
    if uses_v312_plan(protocol):
        guitar_actions = _original_guitar_actions(guitar_actions)
    if uses_v311_plan(protocol) and channel in ('piano_original', 'independent_lead'):
        reattributed = _displaced_piano_refs(snap, guitar_actions)
        if set(n.get('source_refs', ())) & reattributed or any(ref == f'observation/{r}' for r in reattributed):
            return False
    def match(q):
        return (p-q)%12==0
    if channel=='foreground':
        return n['hand']=='right' and any(e['id']==ref and t==e['start_tick'] and match(e['pitch_midi'])
                  for group in snap['plan']['foreground_phrases'] for e in group['events'])
    if channel=='tail':
        from accompaniment_plan_v39 import onset_slot
        for r in snap['plan']['tail_attacks']:
            if 'texture/'+'/'.join(map(str,r['ref']))!=ref or not any(map(match,r['pitches'])):
                continue
            at = round(r['start_tick']/GRID)*GRID
            if precise:
                at = onset_slot(source.gate,source.clock,r['start_us'],at,lead=True)
            if at==t:
                return True
        return False
    if uses_v311_plan(protocol) and (n.get('guitar_note_source') or ref.startswith('guitar_note/')):
        grid = source_note_grid(source,n)
        bar = source.actual_measure_timeline[n['measure']-1]
        proof = n.get('guitar_note_source')
        return (channel == 'guitar_picking' and (t-bar['start_tick']) % grid == 0
                and n['written_end_tick'] >= t+grid and allowed(source.gate['timeline_v38'],t,n.get('source_lead'))
                and any(_guitar_source_id(e) == ref and e['start_tick'] == t
                        and any(r == proof and match(r['pitch_midi']) for r in e.get('note_sources', ()))
                        for e in guitar_actions))
    if ref.startswith('action/'):
        if uses_v310_plan(protocol):
            grid = source_note_grid(source,n)
            bar = source.actual_measure_timeline[n['measure']-1]
            if (t-bar['start_tick'])%grid or n.get('written_end_tick',t+grid)<t+grid:
                return False
            kind = 'source_picking' if channel=='guitar_picking' else 'transcribed_strum'
            return channel in ('guitar_picking','guitar_strum') and any(
                'action/'+e['id']==ref and e['realization_kind']==kind and e['start_tick']==t
                and not (uses_v311_plan(protocol) and e.get('projection_kind'))
                and any(map(match,e['pitches'])) for e in guitar_actions)
        return channel in ('guitar_picking','guitar_strum') and any('action/'+e['id']==ref
                  and e['start_tick']==t and any(map(match,e['pitches'])) for e in source.guitar_actions_v38)
    if not ref.startswith('observation/'):
        return False
    rows = snap['observations']['events']
    ident = ref.split('/',1)[1]
    if precise:
        from accompaniment_plan_v39 import event_rows, onset_slot
        # Index the measured row, applying only the bound resolution for this identifier.
        obs = dict(snap['observations'],events=[rows[int(ident)]] if ident.isdigit() and int(ident)<len(rows)
                   and str(rows[int(ident)]['id'])==ident else rows)
        rows = event_rows(dict(snap,observations=obs),source.clock)
    elif ident.isdigit() and int(ident)<len(rows) and str(rows[int(ident)]['id'])==ident:
        rows = [rows[int(ident)]]
    for r in rows:
        if ref!='observation/'+str(r['id']):
            continue
        guitar = uses_v310_plan(protocol) and (r['id'] in snap['plan'].get('guitar_attacks', ())
                                   or r['id'] in snap['plan']['repeated_support'])
        if (precise and r['id'] not in snap['plan']['attacks']
                and r['id'] not in snap['plan']['repeated_support'] and not guitar):
            return False
        if channel=='piano_original' and r['family'] not in ('piano','bass'):
            from accompaniment_plan_v39 import original_candidate
            r = original_candidate(r,'piano',source.clock) if precise else None
            if r is None:
                return False
        if channel not in ('piano_original','independent_lead','guitar_picking','guitar_strum','foreground_bass'):
            return False
        if precise:
            if guitar and channel in ('guitar_picking','guitar_strum','foreground_bass'):
                from accompaniment_plan_v39 import original_candidate
                r = original_candidate(r,'guitar',source.clock)
                if r is None:
                    return False
            raw = source.clock.tick(r['start_us']/US)
            if uses_v311_plan(protocol) and channel == 'piano_original':
                bars = source.actual_measure_timeline
                _, slot = _piano_slot(r, source.clock, bars, [b['start_tick'] for b in bars], source.gate,
                                      _piano_alignments(snap['plan']))
                return match(r['pitch']) and slot == t
            if channel=='independent_lead':
                bar = source.actual_measure_timeline[n['measure']-1]
                bounds = (bar['start_tick'],bar['end_tick'])
            else:
                bars = source.actual_measure_timeline
                bar = next((b for b in bars if b['start_tick']<=raw<b['end_tick']),bars[0])
                bounds = None
            if uses_v311_plan(protocol) and r['family']=='guitar' and channel in ('guitar_picking','guitar_strum','foreground_bass'):
                observed, _ = _picking_evidence(snap['plan'])
                slot = observed.get(r['id'])
                if not slot or r['id'] in _spacing_omissions(source):
                    return False
                from accompaniment_plan_v310 import onset_slot as fine_slot
                grid = source_note_grid(source,n)
                return (slot['start_tick'] == t and match(slot['pitch']) and n['written_end_tick'] >= t+grid
                        and fine_slot(source.gate,source.clock,slot['source_start_us'],t,grid=grid,lead=True,bounds=(t,t+1))==t)
            if protocol==7 and r['family']=='guitar' and channel in ('guitar_picking','guitar_strum','foreground_bass'):
                if r['id'] in _spacing_omissions(source):
                    return False
                grid = _observation_grid(snap,bar)
                if grid==60:
                    from accompaniment_plan_v310 import grid_slot, onset_slot as fine_slot
                    return (guitar and match(r['pitch']) and n.get('written_end_tick',t+grid)>=t+grid
                            and fine_slot(source.gate,source.clock,r['start_us'],grid_slot(bar,raw,grid),
                                          grid=grid,lead=True,bounds=(bar['start_tick'],bar['end_tick']))==t)
            return (match(r['pitch']) and
                    onset_slot(source.gate,source.clock,r['start_us'],_slot(raw,bar),lead=True,bounds=bounds)==t)
        return match(r['pitch']) and abs(source.clock.tick(r['start_us']/1e6)-t)<=GRID/2+1e-6
    return False


def verify_record(snapshot,arrangement):
    data = arrangement['form_plan'].get(KEY)
    check(data)
    rules = _rules(snapshot)
    if (data['rules']!=rules or data['changes']!=arrangement['fallback_log']
            or data['plan_digest']!=snapshot['plan']['digest']
            or data['decisions_digest']!=_digest(arrangement['source_decisions'])
            or data['performance_digest']!=_digest([arrangement['notes'],arrangement['pedal']])):
        raise ValueError('钢琴原奏、简化过程或最终实响与演奏协议不符')
    return data
