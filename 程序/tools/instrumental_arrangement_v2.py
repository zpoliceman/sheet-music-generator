"""Atomically rebuild instrumental guitar voices on the projected score and original audio clock."""
import accompaniment_policy as accompaniment
from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
from math import ceil, floor

from accompaniment_analysis import SongClock
from accompaniment_arrange import grip_info, validate_playability
from approved_guitar_grips import CONFIG
from guitar_capo import fret_at
from guitar_complete_grip_motion import locked_note_ids
from guitar_song_form import source_digest
from guitar_variable_repeat import measure_timeline
from harmony_v2_guitar import _digest, compute_capo_suggestions
from instrumental_entry_gate import build_entry_gate, lead_window
from instrumental_fingerstyle_v2 import add_texture, containing, plan_positions
from instrumental_melody_v2 import extract_melody
from instrumental_onset_grid import nearest_onset_slot
import instrumental_pure_strum as pure_strum
from instrumental_techniques import VERSION as TECHNIQUE_VERSION, VERSION_V2 as TECHNIQUE_VERSION_V2
from instrumental_rhythm_durations import right_hand_durations
from instrumental_rhythm_v2 import _refresh_guides
from listening_reviews import for_recording

NAME = 'instrumental_arrangement_v2'
VERSION = 2
VOICE_POLICY_VERSION = '3.2'
POLICY = dict(version=VERSION, polyphonic_engine='v3.1', maximum_fret=12, maximum_hand_span=5,
              maximum_shift_frets_per_second=24)
KINDS = {'intro','interlude','outro','instrumental'}
GATES = ('allowed_onset_intervals','ringout_intervals','rest_intervals')


def _merge(spans):
    out = []
    for a,z in sorted(spans):
        if z <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0],max(z,out[-1][1]))
        else:
            out.append((a,z))
    return out


def _subtract(a,z,blocked):
    for x,y in blocked:
        if x >= z:
            break
        if y <= a:
            continue
        if a < x:
            yield a,x
        a = max(a,y)
    if a < z:
        yield a,z


def _clip(rows,blocked,clock):
    return [dict(row,start_tick=a,end_tick=z,
                 start_seconds=row['start_seconds'] if a==row['start_tick'] else max(row['start_seconds'],clock.seconds(a)),
                 end_seconds=row['end_seconds'] if z==row['end_tick'] else min(row['end_seconds'],clock.seconds(z)))
            for row in rows for a,z in _subtract(row['start_tick'],row['end_tick'],blocked)]


def _protection(work, clock, sections, preserve_history_sections=()):
    guitar = work['arrangements']['guitar']
    precise = accompaniment.uses_precise_plan(work.get('accompaniment_v38',{}).get('version'))
    spans = [(s['start_tick'],s['end_tick']) for s in work['shared_analysis']['sections'] if s['kind'] not in KINDS]
    for n in work['accepted_vocal_project'].get('quantized_notes',()):
        if n.get('lyric_index') is not None:
            a,z = n['start_tick'],n['end_tick']
            if n.get('start_seconds') is not None:
                a = min(a,floor(clock.tick(n['start_seconds'])))
            if n.get('end_seconds') is not None:
                z = max(z,ceil(clock.tick(n['end_seconds'])))
            spans.append((a,z))
    if 'accompaniment_v38' in work:
        spans.extend(tuple(pair) for pair in guitar['default_right_hand_plan'].get('picking_ranges',()))
    reviews = []
    for event in guitar.get('selected_pattern_actions',()):
        t = event['start_tick']
        reviews.append((t,event.get('end_tick',t+max(1,event.get('action_span_ticks',1)))))
    keys = set(guitar.get('applied_picking_reviews',()))
    if keys:
        reviews.extend((r['start_tick'],r['end_tick']) for r in
                     for_recording(work['shared_analysis'].get('input_binding',{})).get('picking_reviews',())
                     if r['key'] in keys)
    if precise:
        planner = accompaniment.vocal_planner(guitar['default_right_hand_plan']['policy_version'])
        manual,locked_ticks = planner.protected_plucks(work)
        spans.extend(manual)
    else:
        spans.extend(reviews)
        ids = locked_note_ids(guitar) | set(guitar.get('locked_note_ids',()))
        ids.update(i for e in guitar.get('selected_pattern_actions',()) for i in e.get('note_ids',()))
        locked_ticks = set()
    for n in guitar['notes']:
        if (not containing(sections,n['start_tick'])
                or (n.get('source_melody_id') and n.get('source_attack_seconds') is not None
                    and containing(preserve_history_sections,n['start_tick']))
                or not precise and (n['id'] in ids or any(a<n['end_tick'] and n['start_tick']<z for a,z in reviews)
                    or any(n.get(k) for k in ('locked','_locked','lock_fingering','manual_locked','user_locked',
                                              'locked_fields','reviewed_pluck_id','selection_action_id')))):
            locked_ticks.add(n['start_tick'])
    spans = _merge(spans)
    # Keep every protected pluck and every string of the same action together.
    frozen_ticks = locked_ticks | {n['start_tick'] for n in guitar['notes'] if any(
        a <= n['start_tick'] < z for a,z in spans)}
    fixed, replaced = [], []
    for n in guitar['notes']:
        (fixed if n['start_tick'] in frozen_ticks or not containing(sections,n['start_tick']) else replaced).append(n)
    occupied = _merge(spans+[(n['start_tick'],n['end_tick']) for n in fixed])
    onsets = _merge(spans+[(t,t+1) for t in frozen_ticks])
    if not precise:
        manual = list(reviews)
        manual.extend((r['start_tick'],r['end_tick']) for r in guitar.get('notation_regions',())
                      if r.get('reason')=='explicit_selection')
        manual.extend((n['start_tick'],n['end_tick']) for n in fixed
                      if (n['id'] in ids or any(n.get(k) for k in ('locked','manual_locked','_locked',
                            'lock_fingering','user_locked','locked_fields','reviewed_pluck_id','selection_action_id')))
                      and (n.get('source_melody_id') or n.get('role')=='instrumental_melody' or n.get('melody_accent')))
    return onsets,occupied,spans,fixed,replaced,manual


def _dropped_lead(item, reason, **details):
    return dict(source_id=item.get('source_melody_id', item['id']),
                polyphonic_event_id=item.get('polyphonic_event_id'),
                source_start_seconds=item.get('source_start_seconds', item.get('source_attack_seconds')),
                source_request_pitch_midi=item.get('source_request_pitch_midi', item.get('pitch_midi')),
                reason=reason, **details)


def _lead_rows(melody,allowed,rests,sections,protected,bars,clock,dropped=None,lead_opened_intervals=(),
               *, precision_gate=None, soft=(), hard=(), capo_edges=()):
    notes = []
    dropped = [] if dropped is None else dropped
    starts = [bar['start_tick'] for bar in bars]
    for item in sorted(melody,key=lambda r:(r['source_start_seconds'],-r['voice_weight'],r['id'])):
        sec = item['source_start_seconds']
        is_polyphonic = 'polyphonic_event_id' in item
        if is_polyphonic and item.get('verified_attack') is False and any(
                r['section_id']==item['section_id'] and r['start_seconds']<=sec<r['end_seconds']
                for r in lead_opened_intervals):
            dropped.append(_dropped_lead(item, 'unverified_attack_in_ringout'))
            continue
        gate = (lead_window(allowed, item, sec) if is_polyphonic else
                next((r for r in allowed if not r.get('motif_id') and r['start_seconds'] <= sec < r['end_seconds']),None))
        if gate is None:
            dropped.append(_dropped_lead(item, 'outside_allowed_onset'))
            continue
        raw = clock.tick(sec)
        tick = nearest_onset_slot(clock, sec, bars, gate, starts)
        if precision_gate is not None and tick is not None:
            from accompaniment_plan_v39 import onset_slot
            tick = onset_slot(precision_gate,clock,round(sec*1_000_000),tick,lead=True,
                              bounds=(gate['start_tick'],gate['end_tick']),barriers=hard,cuts=capo_edges)
        limit = 120 if precision_gate is not None else 60
        if tick is None or (accompaniment.verified_motif(item) and abs(raw - tick) > limit + 1.e-6):
            dropped.append(_dropped_lead(item, 'no_writable_grid_slot'))
            continue
        before_origin = sec < clock.seconds(starts[0])
        if (tick == starts[0] and notes and notes[-1]['start_tick'] >= tick
                and notes[-1]['source_attack_seconds'] < clock.seconds(starts[0])
                and notes[-1]['source_attack_seconds'] < sec):
            # Distinct recorded plucks can precede a score whose first writable
            # tick is zero. Reserve its first slot for the earliest source attack.
            following = notes[-1]['start_tick'] + 120
            if (following < min(bars[0]['end_tick'], gate['end_tick'])
                    and clock.seconds(following) < item['source_end_seconds']):
                tick = following
            else:
                dropped.append(_dropped_lead(item, 'pickup_slot_occupied', tick=tick))
                continue
        if notes and tick < notes[-1]['start_tick']:
            dropped.append(_dropped_lead(item, 'would_reverse_attack_order', tick=tick))
            continue
        section = containing(sections,tick)
        if section is None:
            dropped.append(_dropped_lead(item, 'outside_instrumental_section', tick=tick))
            continue
        stop = min(clock.total_ticks,bars[-1]['end_tick'],section['end_tick'],next((a for a,z in protected if a>tick),clock.total_ticks),
                   next((r['start_tick'] for r in rests if r['start_tick']>=tick),section['end_tick']))
        if precision_gate is not None:
            edge = section['end_tick']
            if edge in soft and 0<edge-tick<120:
                stop = min(clock.total_ticks,bars[-1]['end_tick'],tick+120,
                           *(a for a,z in protected if tick<a and a!=edge),
                           *(a for a,z in hard if tick<a),
                           *(r['start_tick'] for r in rests if r['start_tick']>=tick))
            stop = min(stop, *(a for a in capo_edges if a>tick),
                       *(a for a,z in hard if a>tick), clock.total_ticks)
        target = clock.tick(item['source_end_seconds'])
        if before_origin and target <= tick:
            target = tick + max(120, target - raw)
        # Keep the acoustic release separately. Round the *duration* from its
        # real bar-relative attack, then fit whole sixteenths before any hard stop.
        units = min(max(1,round((target-tick)/120)), (stop-tick)//120)
        if units < 1:
            dropped.append(_dropped_lead(item, 'insufficient_room_before_boundary', tick=tick))
            continue
        end = tick + units*120
        n = dict(id='inst2_'+item['id'],source_melody_id=item['id'],source_request_pitch_midi=item['pitch_midi'],
                 source_backbone_pitch_midi=item['pitch_midi'],source_attack_seconds=sec,
                 source_end_seconds=item['source_end_seconds'],start_tick=tick,end_tick=end,
                 section=section['kind'],section_id=item['section_id'],source='instrumental_melody_v2',
                 role='instrumental_melody',instrumental_arrangement_v2=True,
                 onset_strength=item['onset_strength'],relative_peak=item['relative_peak'],voice_weight=item['voice_weight'])
        if 'source_band_end_seconds' in item:
            n['source_band_end_seconds']=item['source_band_end_seconds']
        if accompaniment.verified_motif(item):
            n.update({k:item[k] for k in accompaniment.MOTIF_FIELDS})
            n['source_start_seconds'] = sec
        for key in ('polyphonic_event_id', 'stream_mode', 'source_backend', 'verified_attack',
                    'rescue_verified', 'rescue_reason'):
            if key in item:
                n[key] = item[key]
        if notes and notes[-1]['start_tick']==tick:
            previous = notes[-1]
            band_end = previous.get('source_band_end_seconds',previous['source_end_seconds'])
            previous_duration = previous['source_end_seconds']-previous['source_attack_seconds']
            landing = (is_polyphonic and previous.get('polyphonic_event_id')
                       and previous_duration < .110 and 0 < sec-previous['source_attack_seconds'] <= .155
                       and item['source_end_seconds']-sec > previous_duration
                       and 1 <= abs(previous['source_request_pitch_midi']-n['source_request_pitch_midi']) <= 2)
            keep_sustain = (not is_polyphonic and previous['source_request_pitch_midi'] != n['source_request_pitch_midi']
                            and band_end > sec+.045 and previous['onset_strength'] >= .42
                            and previous['voice_weight'] >= .90*n['voice_weight'])
            if is_polyphonic:
                # V3 already selected a physical attack and release for each lead event.
                # On a crowded slot rank the attack itself, including its fit to this slot.
                prior_distance = abs(clock.tick(previous['source_attack_seconds'])-tick)
                next_distance = abs(raw-tick)
                prior_rank = (previous.get('verified_attack') is True,
                              previous['voice_weight']-.15*min(1.,prior_distance/120))
                next_rank = (n.get('verified_attack') is True,
                             n['voice_weight']-.15*min(1.,next_distance/120))
                prefer_next = next_rank > prior_rank
                weaker = 'lower_rank_in_same_grid_slot'
            else:
                prefer_next = n['voice_weight']>previous['voice_weight']
                weaker = 'weaker_lead_in_same_slot'
            if (accompaniment.verified_motif(previous) or accompaniment.verified_motif(n)):
                landing = keep_sustain = False
                if accompaniment.lead_priority(previous) != accompaniment.lead_priority(n):
                    prefer_next = accompaniment.lead_priority(n) > accompaniment.lead_priority(previous)
            if landing:
                dropped.append(_dropped_lead(previous, 'ornament_before_longer_landing', tick=tick,
                                             kept_source_id=n['source_melody_id']))
                notes[-1] = n
            elif keep_sustain:
                dropped.append(_dropped_lead(n, 'sustained_lead_in_same_slot', tick=tick,
                                             kept_source_id=previous['source_melody_id']))
                previous['source_end_seconds']=band_end
                units = min(max(1, round((clock.tick(band_end)-tick)/120)), (stop-tick)//120)
                previous['end_tick']=tick+120*units
            elif prefer_next:
                dropped.append(_dropped_lead(previous, weaker, tick=tick,
                                             kept_source_id=n['source_melody_id']))
                notes[-1]=n
            else:
                dropped.append(_dropped_lead(n, weaker, tick=tick,
                                             kept_source_id=previous['source_melody_id']))
            continue
        if notes and notes[-1]['end_tick']>tick:
            previous = notes[-1]
            length = (tick-previous['start_tick'])//120*120
            if not length:
                if previous['voice_weight'] >= n['voice_weight']:
                    dropped.append(_dropped_lead(n, 'no_full_grid_unit_between_attacks', tick=tick,
                                                 kept_source_id=previous['source_melody_id']))
                    continue
                dropped.append(_dropped_lead(previous, 'no_full_grid_unit_between_attacks', tick=tick,
                                             kept_source_id=n['source_melody_id']))
                notes.pop()
            else:
                previous['end_tick']=previous['start_tick']+length
        notes.append(n)
    return notes


def _nc(work,rests,clock,*,trim_fragments=False):
    harmony, guitar = work['harmony_v2'],work['arrangements']['guitar']
    original = {}
    for i,m in enumerate(harmony['measures']):
        bar_start,bar_end = m['start_tick'],m['end_tick']
        pieces = _merge((max(bar_start,r['start_tick']),min(bar_end,r['end_tick'])) for r in rests)
        if not pieces or not m['events']:
            continue
        # A breath after a played note retains its chord. Silence at a bar entrance can clear a diagram.
        a,z = pieces[0]
        if a!=bar_start or any(n['start_tick']<z and a<n['end_tick'] for n in guitar['notes']):
            continue
        ids = {e['chord_id'] for e in m['events']}
        rows = [h for h in guitar['readable_harmony'] if h['id'] in ids]
        original[str(i)] = dict(events=deepcopy(m['events']),rows=deepcopy(rows))
        # A rest cutting into a chord can leave less than one writable sixteenth.
        # Extend the no-chord display only over an empty remnant, never over a played attack.
        if trim_fragments:
            for event in m['events']:
                left, right = a + event['at'], a + event['end_at']
                if (left < z < right and right - z < 120
                        and not any(n['start_tick'] < right and z < n['end_tick'] for n in guitar['notes'])):
                    z = right
                    break
        m['events'] = [dict(e,at=max(z-a,e['at'])) for e in m['events'] if e['end_at']>z-a]
        remaining = {e['chord_id'] for e in m['events']}
        clipped = [dict(h,start_tick=max(z,h['start_tick']),start_seconds=clock.seconds(max(z,h['start_tick'])))
                   for h in rows if h['id'] in remaining]
        nc = dict(id=f'inst2_rest_{a}',start_tick=a,end_tick=z,start_seconds=clock.seconds(a),end_seconds=clock.seconds(z),
                  root_pc=None,bass_pc=None,quality='',pitch_classes=[],identity=[None,'',None],name='N.C.',
                  bass_is_inversion=False,functional_root=None,key=rows[0]['key'])
        guitar['readable_harmony'] = [h for h in guitar['readable_harmony'] if h['id'] not in ids]+[nc,*clipped]
    if original:
        guitar['readable_harmony'].sort(key=lambda h:h['start_tick'])
        for d in guitar.get('fingering_diagrams',()):
            row = next((r for r in guitar['readable_harmony'] if r['id']==d['chord_id']),None)
            if row:
                d['start_tick']=max(row['start_tick'],d['start_tick'])
        valid_ids = {r['id'] for r in guitar['readable_harmony'] if r['root_pc'] is not None}
        guitar['fingering_diagrams']=[d for d in guitar.get('fingering_diagrams',())
                                     if d['chord_id'] in valid_ids and d['start_tick']<d['end_tick']]
        harmony['digest'] = _digest([harmony['measures'],sha256(CONFIG.read_bytes()).hexdigest()])
        harmony['capo_suggestions'] = compute_capo_suggestions(work,harmony)
    return original


def _events(guitar,bars,fixed,strums,old_events):
    ids = {n['id'] for n in guitar['notes'] if n['id'] not in fixed}
    by_tick = defaultdict(list)
    for n in guitar['notes']:
        by_tick[n['start_tick']].append(n)
    events = [e for e in old_events if e['start_tick'] in by_tick and e.get('note_ids') and
              set(e.get('note_ids',()))<=fixed and not any(n['id'] in ids for n in by_tick[e['start_tick']])]
    for bar in bars:
        groups={t:ns for t,ns in by_tick.items() if bar['start_tick']<=t<bar['end_tick']}
        durations=right_hand_durations(bar['start_tick'],bar['end_tick'],bar['meter'],bar.get('pickup'),groups)
        for t,group in groups.items():
            if not any(n['id'] in ids for n in group):
                continue
            action = strums.get(t,{})
            if action.get('pattern_id')==pure_strum.PATTERN:
                fields = dict(right_hand_duration_ticks=action['action_span_ticks'],
                              right_hand_duration_source='instrumental_rhythm_v2')
                for n in group:
                    n.update(fields)
                source = action['source'] if action.get('realization_kind')=='transcribed_strum' else NAME
                events.append(dict(action,source=source,stroke=action['direction'],onset_origin=NAME,**fields))
                continue
            fields=dict(right_hand_duration_ticks=durations[t],right_hand_duration_source='instrumental_rhythm_v2')
            for n in group:
                n.update(fields)
            sweep = t in strums and len(group)>1
            events.append(dict(start_tick=t,note_ids=[n['id'] for n in group],
                               kind='strum' if sweep else 'pinch' if len(group)>1 else 'pluck',
                               stroke=strums[t].get('stroke') if sweep else None,
                               source=NAME,chord_id=group[0].get('chord_id'),onset_origin=NAME,**fields))
    guitar['attack_events'] = sorted(events,key=lambda e:e['start_tick'])


def restore_derived_guitar_layers(work):
    """只在私有副本撤回上次器乐派生层，返回完整旧报告供缓存核验和离线回退。"""
    old = work.pop(NAME, None)
    if old and old.get('replay'):
        unchanged = (old.get('result_harmony_digest') == work['harmony_v2'].get('digest')
                     and work['harmony_v2'].get('source_digest') == source_digest(work))
        _restore(work, old)
        # Refresh the harmony cache only when the user left the bound music intact.
        if unchanged:
            work['harmony_v2']['source_digest'] = source_digest(work)
    return old


def _restore(work,old):
    backup = old['replay']
    g = work['arrangements']['guitar']
    if old.get('vocal_strum_transitions'):
        from strum_interlude_v37 import restore
        restore(g,old['vocal_strum_transitions'])
    if old.get('pure_strum_sections'):
        g['default_pattern_actions'] = [e for e in g['default_pattern_actions']
                                        if e.get('pattern_id')!=pure_strum.PATTERN]
        g['fingering_diagrams'] = [d for d in g.get('fingering_diagrams',())
                                   if d.get('source')!='instrumental_pure_strum']
        g['pure_strum_sections'] = []
    ids = locked_note_ids(g) | set(g.get('locked_note_ids',()))
    ids.update(i for e in g.get('selected_pattern_actions',()) for i in e.get('note_ids',()))
    ids.update(old.get('protected_note_ids', ()))
    keep = [n for n in g['notes'] if not n.get(NAME) or n['id'] in ids or
            any(n.get(k) for k in ('locked','manual_locked','_locked','lock_fingering','user_locked',
                                    'locked_fields','reviewed_pluck_id','selection_action_id'))]
    fixed_ticks = {n['start_tick'] for n in keep if n.get(NAME)}
    keep_ids = {n['id'] for n in keep}
    keep.extend(n for n in g['notes'] if n['start_tick'] in fixed_ticks and n['id'] not in keep_ids)
    keep_ids = {n['id'] for n in keep}
    g['notes'] = sorted(keep+deepcopy([n for n in backup['notes'] if n['id'] not in keep_ids
                                      and n['start_tick'] not in fixed_ticks]),key=lambda n:n['start_tick'])
    generated_sources = {NAME}
    if old.get('pure_strum_policy_version') in (3,4):
        generated_sources.add('instrumental_pure_strum')
    g['attack_events'] = sorted([e for e in g['attack_events'] if e.get('source') not in generated_sources or
                                 e['start_tick'] in fixed_ticks]+deepcopy([e for e in backup['events']
                                 if e['start_tick'] not in fixed_ticks]),
                                key=lambda e:e['start_tick'])
    if 'finger_barres' in backup:
        if backup['finger_barres'] is None:
            g.pop('finger_barres', None)
        else:
            g['finger_barres'] = deepcopy(backup['finger_barres'])
    harmony = work['harmony_v2']
    g.pop(NAME,None)
    if old.get('result_harmony_digest')!=harmony.get('digest'):
        # The user supplied a new final harmony. Only recover the source notes and old actions.
        return
    for i,restore in backup['chords'].items():
        bar = harmony['measures'][int(i)]
        bar['events']=deepcopy(restore['events'])
        g['readable_harmony']=[h for h in g['readable_harmony'] if not bar['start_tick']<=h['start_tick']<bar['end_tick']]
        g['readable_harmony'].extend(deepcopy(restore['rows']))
    if backup['chords']:
        g['readable_harmony'].sort(key=lambda h:h['start_tick'])
        harmony['digest']=backup['harmony_digest']
        g['fingering_diagrams']=deepcopy(backup['diagrams'])
        harmony['capo_suggestions']=deepcopy(backup['suggestions'])


def _voice_policy(gate, *, pure=False, techniques=False, version='3.1', accompaniment_policy_version=None):
    if version not in ('3.1','3.2','3.3'):
        raise ValueError('未知声部策略')
    binding = gate.get('source_bindings', {}).get('drums')
    drums = ({'sha256': binding['sha256'], 'offset_seconds': binding.get('offset_seconds', 0.)}
             if binding else None)
    policy = dict(voice_policy_version=version, drums_available=bool(drums), drums=drums)
    if accompaniment_policy_version is not None:
        policy[accompaniment.KEY] = accompaniment_policy_version
        required = accompaniment.voice_for(accompaniment_policy_version)
        if version != required:
            raise ValueError(f'{accompaniment_policy_version} 伴奏要求 {required} 声部')
    elif version == '3.3':
        raise ValueError('声部 3.3 需要支持动机的伴奏策略')
    if pure:
        policy['pure_strum_policy_version'] = (accompaniment.pure_strum_policy_for(accompaniment_policy_version)
                                               if accompaniment_policy_version else pure_strum.VERSION)
        if accompaniment.uses_continuity(accompaniment_policy_version):
            module = accompaniment.pure_strum_module(policy['pure_strum_policy_version'])
            policy['pure_strum_config_digest'] = module.pure_strum_config_digest()
    if techniques:
        policy['technique_policy_version'] = (TECHNIQUE_VERSION_V2 if accompaniment.uses_v311_plan(accompaniment_policy_version)
                                              else TECHNIQUE_VERSION)
    return policy


def _read_bound_evidence(evidence, binding_digest, *, accompaniment_policy_version=None):
    if not evidence or evidence.get('input_binding_digest') != binding_digest:
        raise ValueError('当前录音绑定与离线重放材料不匹配')
    gate, melody = evidence['gate'], evidence['melody']
    policy = {}
    if accompaniment.enabled(evidence) and 'voice_policy_version' not in evidence:
        raise ValueError('伴奏缺少声部版本')
    if 'voice_policy_version' in evidence:
        version = evidence['voice_policy_version']
        if melody.get('polyphonic_ir', {}).get('voice_policy_version', version) != version:
            raise ValueError('器乐声部策略与多音证据冲突')
        policy = _voice_policy(gate, version=version, pure='pure_strum_policy_version' in evidence,
                               techniques='technique_policy_version' in evidence,
                               accompaniment_policy_version=evidence.get(accompaniment.KEY))
        if accompaniment.uses_continuity(evidence.get(accompaniment.KEY)) and (
                'pure_strum_policy_version' not in policy or type(evidence.get('pure_strum_policy_version')) is not int):
            raise ValueError('器乐重放缺少纯扫弦策略')
        if accompaniment.uses_transcribed_strum(evidence.get(accompaniment.KEY)):
            import strum_effective_gate as gates
            policy['pure_strum_config_digest'] = accompaniment.pure_strum_module(policy['pure_strum_policy_version']).bound_config(
                evidence.get('pure_strum_config_digest'))
            gates.validate(evidence)
            policy.update({k:evidence[k] for k in gates.FIELDS})
            policy['clock_digest'] = evidence['clock_digest']
            if accompaniment.uses_shared_plan(policy[accompaniment.KEY]):
                from accompaniment_plan_v38 import KEY, validate_snapshot
                validate_snapshot(evidence.get(KEY),protocol=accompaniment.performance_protocol_for(policy[accompaniment.KEY]))
                policy.update({KEY:evidence[KEY], 'instrument_gate':evidence['instrument_gate']})
        if 'frozen_performance' in evidence and accompaniment.enabled(policy):
            policy['frozen_performance'] = deepcopy(evidence['frozen_performance'])
        if 'finger_policy_version' in evidence:
            from guitar_finger_continuity import VERSION as finger_version
            policy['finger_policy_version'] = finger_version
        if any(key not in evidence or evidence[key] != value for key, value in policy.items()):
            raise ValueError('器乐离线重放材料的声部策略或鼓轨绑定不匹配')
    digest_material = [binding_digest, gate, melody, policy] if policy else [binding_digest, gate, melody]
    if (policy or 'digest' in evidence) and evidence.get('digest') != _digest(digest_material):
        raise ValueError('器乐离线重放材料摘要不匹配')
    if accompaniment_policy_version is not None:
        if accompaniment.KEY in evidence and evidence[accompaniment.KEY] != accompaniment_policy_version:
            raise ValueError('不能重新标记已绑定的伴奏策略')
        _voice_policy(gate, version=policy.get('voice_policy_version'),
                      accompaniment_policy_version=accompaniment_policy_version)
        policy[accompaniment.KEY] = accompaniment_policy_version
    return deepcopy(gate), deepcopy(melody), policy


def _lost_polyphonic_evidence(previous, gate, melody):
    ir = (previous or {}).get('melody', {}).get('polyphonic_ir', {})
    current = melody.get('polyphonic_ir', {})
    if ir.get('cache_key') and not current.get('cache_key'):
        return True
    return bool(ir and previous['gate'].get('source_bindings') and not gate.get('source_bindings'))


def _same_recording(previous, gate, digest):
    if not previous or previous.get('input_binding_digest') != digest:
        return False
    old_sources = previous['gate'].get('source_bindings', {})
    new_sources = gate.get('source_bindings', {})
    return all(old_sources[name].get(k, 0) == new_sources[name].get(k, 0)
               for name in old_sources.keys() & new_sources.keys() for k in ('sha256','offset_seconds'))


def rebuild_instrumentals_v2(project, *, source_dir=None, sources=None, cache_dir=None,
                            bound_evidence=None, position_profile=None, _restored=False,
                            voice_policy_version=None, ymt3_policy="auto",
                            accompaniment_policy_version=None, frozen_performance=None, repeat_plan=None,
                            _previous=None, legacy_fingering=False, legacy_right_hand=False, strum_evidence=None,
                            observation_replay=None, reentry_sections=None):
    """Validate a private revision, then publish. Missing evidence leaves historical scores intact."""
    if accompaniment_policy_version is None and bound_evidence and accompaniment.enabled(bound_evidence):
        accompaniment_policy_version = bound_evidence[accompaniment.KEY]
    if not _restored and accompaniment.uses_shared_plan(accompaniment_policy_version):
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        prior = project['arrangements']['guitar'].get('instrumental_voice_replay',{})
        prepare_default_instrumentals(project,source_dir=source_dir,cache_dir=cache_dir,repeat_plan=repeat_plan,
                                      position_profile=position_profile,ymt3_policy=ymt3_policy,
                                      accompaniment_policy_version=accompaniment_policy_version,
                                      bound_evidence=bound_evidence,vocal_strum_evidence=prior.get('vocal_strum_evidence'),
                                      strum_evidence=strum_evidence,observation_replay=observation_replay,
                                      reentry_sections=reentry_sections)
        return project[NAME]
    if (not _restored and not bound_evidence and accompaniment_policy_version is None
            and voice_policy_version is None and not (legacy_fingering or legacy_right_hand)
            and accompaniment.new_recording(project) and not project.get('right_hand_selection')):
        from guitar_pattern_selection import has_selection
        if has_selection(project):
            return dict(version=VERSION,status='right_hand_selection')
        # 新录音必须由上层一次性准备两类右手共用的证据。带旧绑定的重建不会进入这里。
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        prepare_default_instrumentals(project,source_dir=source_dir,cache_dir=cache_dir,repeat_plan=repeat_plan,
                                      position_profile=position_profile,ymt3_policy=ymt3_policy,
                                      accompaniment_policy_version=accompaniment.CURRENT)
        return project[NAME]
    vocal_strum = (accompaniment_policy_version is not None
                   and accompaniment.uses_vocal_strum(accompaniment_policy_version))
    if voice_policy_version is None:
        voice_policy_version = (accompaniment.voice_for(accompaniment_policy_version)
                                if accompaniment_policy_version else VOICE_POLICY_VERSION)
    if bound_evidence is None:
        _voice_policy({},version=voice_policy_version,accompaniment_policy_version=accompaniment_policy_version)
    def skipped(reason):
        return dict(version=VERSION,status=reason)
    if project.get('right_hand_selection'):
        return skipped('right_hand_selection')
    if not project.get('arrangements',{}).get('guitar') or not project.get('harmony_v2',{}).get('measures'):
        return skipped('no_final_guitar_harmony')
    work = project if _restored else deepcopy(project)
    old = _previous if _restored else restore_derived_guitar_layers(work)
    g=work['arrangements']['guitar']
    shared,vocal=work['shared_analysis'],work['accepted_vocal_project']
    sections=[s for s in shared.get('sections',()) if s['kind'] in KINDS]
    if (not sections and not vocal_strum) or not vocal.get('timing',{}).get('knots'):
        return skipped('no_instrumental_clock')
    evidence_mode = 'analysis'
    binding_digest = _digest(shared.get('input_binding',{}))
    if bound_evidence is not None:
        gate,melody,voice_policy = _read_bound_evidence(bound_evidence, binding_digest,
                                                          accompaniment_policy_version=accompaniment_policy_version)
        evidence_mode = bound_evidence.get('evidence_mode', 'analysis')
    elif observation_replay is not None:
        _,melody,previous_policy = _read_bound_evidence(observation_replay,binding_digest)
        gate = deepcopy(previous_policy['instrument_gate'])
        voice_policy = _voice_policy(gate,version=voice_policy_version,pure=True,techniques=True,
                                     accompaniment_policy_version=accompaniment_policy_version)
        voice_policy.update(pure_strum_config_digest=previous_policy['pure_strum_config_digest'],
                            finger_policy_version=previous_policy['finger_policy_version'],
                            clock_digest=previous_policy['clock_digest'],instrument_gate=gate,
                            original_gate=gate)
        evidence_mode = observation_replay.get('evidence_mode','analysis')
    else:
        gate=build_entry_gate(shared,vocal,g,sources,source_dir=source_dir)
        previous = (old or {}).get('replay',{}).get('evidence')
        previous_ir = (previous or {}).get('melody',{}).get('polyphonic_ir',{})
        same_recording = _same_recording(previous, gate, binding_digest)
        expected_sha = previous_ir.get('cache_sha256') if same_recording else None
        context = None
        if voice_policy_version in ('3.2','3.3'):
            clock = SongClock(vocal)
            context = (shared.get('measure_textures', ()), measure_timeline(work),
                       [dict(e,start_tick=b['start_tick']+e['at'],end_tick=b['start_tick']+e['end_at'])
                        for b in work['harmony_v2']['measures'] for e in b['events']],
                       _protection(work,clock,sections)[-1])
        melody=extract_melody(shared,vocal,g,gate,sources,source_dir=source_dir,cache_dir=cache_dir,
                              expected_cache_sha256=expected_sha, voice_policy_version=voice_policy_version,
                              ymt3_policy='required' if vocal_strum else ymt3_policy, strum_context=context,
                              allow_empty=vocal_strum)
        if ((not gate.get('source_bindings') and not melody.get('bindings'))
                or (ymt3_policy != "off" and same_recording and _lost_polyphonic_evidence(previous, gate, melody))):
            if not old or ymt3_policy == "off":
                return skipped('no_audio_or_cache')
            gate,melody,voice_policy = _read_bound_evidence(previous, binding_digest,
                                                              accompaniment_policy_version=accompaniment_policy_version)
            evidence_mode = 'bound_offline_replay'
        else:
            current = not legacy_right_hand and not legacy_fingering
            voice_policy = _voice_policy(gate, pure=current, techniques=current, version=voice_policy_version,
                                         accompaniment_policy_version=accompaniment_policy_version)
            if not legacy_fingering:
                from guitar_finger_continuity import VERSION as finger_version
                voice_policy['finger_policy_version'] = finger_version
            if 'verified_lead_attacks' in melody:
                gate=build_entry_gate(shared,vocal,g,sources,source_dir=source_dir,
                                      verified_lead_attacks=melody['verified_lead_attacks'],initial_gate=gate)
    enhanced = accompaniment.enabled(voice_policy)
    if enhanced and frozen_performance:
        voice_policy.setdefault('frozen_performance', deepcopy(frozen_performance))
    frozen = voice_policy.get('frozen_performance')
    ir = melody.get('polyphonic_ir', {})
    transcribed = accompaniment.uses_transcribed_strum(accompaniment_policy_version)
    if transcribed:
        import strum_effective_gate as gates
        clock_digest = _digest(vocal['timing'])
        if 'original_gate' in voice_policy:
            gate = deepcopy(voice_policy.get('instrument_gate',voice_policy['original_gate']))
            if clock_digest!=voice_policy['clock_digest']:
                gate = gates.reproject(gate,SongClock(vocal))
        voice_policy['clock_digest'] = clock_digest
    shared_plan = accompaniment.uses_shared_plan(accompaniment_policy_version)
    if shared_plan:
        from accompaniment_plan_v38 import KEY, combine, filter_guitar
        snapshot = work[KEY]
        from accompaniment_plan_v38 import bind_foreground
        voice_policy['instrument_gate'] = gate
        gate = combine(gate,snapshot,SongClock(vocal),ir,harmony_windows=shared.get('harmony_windows',()))
        snapshot = bind_foreground(snapshot,ir,gate,SongClock(vocal),(bound_evidence or {}).get(KEY))
        work[KEY] = voice_policy[KEY] = snapshot
        g['default_right_hand_plan']['shared_plan_digest'] = snapshot['plan']['digest']
        vocal_planner = accompaniment.vocal_planner(accompaniment.right_hand_for(accompaniment_policy_version))
        vocal_planner.bridge(work,gate,ir)
        if accompaniment.uses_precise_plan(accompaniment_policy_version):
            barriers,fixed_ticks = vocal_planner.protected_plucks(work)
            valid = vocal_planner.picking_validator(g,snapshot,gate,SongClock(vocal),protection=barriers,
                                                   fixed_ticks=fixed_ticks,lead_voice=ir.get('lead_voice',()))
            filter_guitar(g,gate['timeline_v38'],precision_gate=gate,protected=fixed_ticks,picking_valid=valid)
            vocal_planner.refresh_picking_ranges(g)
        else:
            filter_guitar(g,gate['timeline_v38'])
    section_evidence = {(r['start_tick'],r['end_tick']):r['section_status'] for r in ir.get('sections',())}
    if not (melody['notes'] or gate['rest_intervals'] or old or (vocal_strum and not sections and ir.get('cache_sha256'))
            or any(status != 'no_evidence' for status in section_evidence.values())):
        return skipped('no_music_evidence')
    clock=SongClock(vocal)
    bars=measure_timeline(work)
    preserve_history = [s for s in sections
                        if section_evidence.get((s['start_tick'],s['end_tick']))=='no_evidence']
    protected,occupied,protected_spans,fixed,replaced,manual=_protection(work,clock,sections,preserve_history)
    intervals={k:_clip(gate[k],protected if k=='allowed_onset_intervals' else occupied,clock) for k in GATES}
    allowed,rests=intervals['allowed_onset_intervals'],intervals['rest_intervals']
    raw=list(melody['notes'])
    if accompaniment.uses_precise_plan(accompaniment_policy_version):
        # A measured outro reattack can come from a time-frequency observation
        # after the four-view event stream has already ended.
        for r in snapshot['plan']['tail_attacks']:
            section = containing(ir['sections'],r['start_tick'])
            if not section or r['ref'] not in gate['section_activity_v38'][section['section_id']]['texture_refs']:
                continue
            sec = r['start_us']/1_000_000
            pitch = min(r['pitches'],key=lambda p:(abs(p-64),p))
            if any(abs(n['source_start_seconds']-sec)<=.042 and (n['pitch_midi']-pitch)%12==0 for n in raw):
                continue
            raw.append(dict(id='measured_tail_'+'_'.join(map(str,r['ref'])),section_id=section['section_id'],
                            source_start_seconds=sec,source_end_seconds=clock.seconds(r['start_tick']+240),
                            pitch_midi=pitch,onset_strength=.6,relative_peak=.5,voice_weight=.55,
                            source_backend='measured_tail',verified_attack=True))
    # Older acoustic analyzers did not distinguish an empty section from missing evidence.
    if not ir:
        for s in sections:
            if any(s['start_tick']-0.5<=clock.tick(n['source_start_seconds'])<s['end_tick']+.5 for n in raw):
                continue
            for n in replaced:
                if (s['start_tick']<=n['start_tick']<s['end_tick'] and n.get('source_melody_id')
                        and n.get('source_attack_seconds') is not None):
                    raw.append(dict(id=n['id'],source_start_seconds=n['source_attack_seconds'],
                                    source_end_seconds=clock.seconds(n['end_tick']),section_id=str(s['start_tick']),
                                    pitch_midi=n.get('source_request_pitch_midi',n['pitch_midi']),
                                    onset_strength=.55,relative_peak=.5,voice_weight=.5))
    dropped_leads = []
    portable = accompaniment.uses_v312_plan(accompaniment_policy_version)
    if portable:
        from accompaniment_plan_v312 import rejected_foreground

        kept = []
        for n in raw:
            if rejected_foreground(n, gate):
                dropped_leads.append(_dropped_lead(n, 'foreground_evidence'))
            else:
                kept.append(n)
        raw = kept
    if shared_plan:
        # 短无词填唱只占主唱声部。不能把原型里同步的旧器乐碎音冻结成不可替换拨弦。
        from strum_interlude_v37 import _partners
        responses = [s for s in sections if s['kind']=='interlude'
                     and _partners(g['default_right_hand_plan'],s['start_tick'],s['end_tick'])]
        sung = [(n['start_tick'],n['end_tick']) for n in snapshot['plan']['voice']
                if n['kind']=='wordless_vocal' and not containing(responses,n['start_tick'])]
        lead_allowed = _clip(allowed,_merge(sung),clock)
    else:
        lead_allowed = allowed
    lead_options = {}
    if accompaniment.uses_precise_plan(accompaniment_policy_version):
        hard,_ = vocal_planner.hard_protection(work)
        lead_options.update(precision_gate=gate,soft=vocal_planner.soft_boundaries(snapshot['plan']['effective_sections']),
                            hard=hard,capo_edges=[r['start_tick'] for r in g.get('configuration',{}).get('capo_segments',())])
    leads=_lead_rows(raw,lead_allowed,rests,sections,protected_spans,bars,clock,dropped_leads,
                     gate.get('lead_opened_intervals',()),**lead_options)
    if shared_plan:
        from accompaniment_plan_v38 import guitar_foreground
        backing = guitar_foreground(leads,dropped_leads,gate['foreground_phrases'],protected_spans, measured=portable)
    # A protected melody sustain already occupies one string. Represent its
    # source pitch once, even if a second detector proposed another onset.
    sustained = [n for n in fixed if n.get('role')=='instrumental_melody']
    merged = []
    playable_leads = []
    for lead in leads:
        held = next((n for n in sustained if n['start_tick'] <= lead['start_tick'] < n['end_tick']
                     and n.get('source_request_pitch_midi',n['pitch_midi'])==lead['source_request_pitch_midi']),None)
        if held:
            merged.append(dict(source_id=lead['source_melody_id'],protected_id=held['id'],tick=lead['start_tick']))
            dropped_leads.append(_dropped_lead(lead,'merged_into_protected_unison',tick=lead['start_tick'],
                                               protected_id=held['id']))
        else:
            playable_leads.append(lead)
    leads = playable_leads
    fixed_ids={n['id'] for n in fixed}
    for n in leads:
        while n['id'] in fixed_ids:
            n['id'] += '_new'
    texture_allowed = (_clip(gate['texture_onset_intervals'],protected,clock)
                       if 'texture_onset_intervals' in gate else allowed)
    strums={e['start_tick']:e for e in g.get('attack_events',()) if e.get('kind')=='strum'
            and containing(texture_allowed,e['start_tick'])}
    if frozen:
        positions = deepcopy(frozen['positions'])
        for n in leads:
            prior = frozen['leads'].get(n['id'])
            if prior:
                if any(n[k] != prior[k] for k in ('start_tick','end_tick','source_request_pitch_midi')):
                    raise ValueError('冻结的器乐主音与当前拍轴不匹配')
                n.update(deepcopy(prior))
        g['instrumental_techniques'] = deepcopy(frozen['techniques'])
    else:
        if portable:
            from accompaniment_plan_v312 import foreground_accompaniment
            foreground_accompaniment(leads, snapshot, clock)
        positions=plan_positions(g,clock,fixed,leads,bars,profile=position_profile,profile_sections=sections,
                                 voice_policy_version=voice_policy.get("voice_policy_version"),
                                  precise=accompaniment.uses_precise_plan(accompaniment_policy_version))
    chords=[dict(e,start_tick=b['start_tick']+e['at'],end_tick=b['start_tick']+e['end_at'])
            for b in work['harmony_v2']['measures'] for e in b['events']]
    audit, sweeps = {}, []
    original_events = list(g.get('attack_events',()))
    if voice_policy.get('pure_strum_policy_version'):
        blocked = _merge(occupied+manual+[(e['start_tick'],e['start_tick']+e['action_span_ticks'])
                                          for e in g.get('default_pattern_actions',())])
        # 用新入账证据做历史右手对照时，只记录原主音，不对任何段落应用新扫弦。
        planner = accompaniment.pure_strum_module(voice_policy['pure_strum_policy_version'])
        transitions = None
        if transcribed and voice_policy['pure_strum_config_digest']==planner.pure_strum_config_digest():
            from strum_interlude_v37 import Transitions
            transitions = Transitions(work,protected_spans,manual,fixed,reentry_sections=reentry_sections)
        audit, actions, sweeps = planner.plan(shared,{} if legacy_right_hand else ir,gate,g,bars,
                                                clock,chords,blocked,manual,leads,fixed,
                                                **(dict(strum_evidence=strum_evidence,transitions=transitions,
                                                        policy_config=voice_policy['pure_strum_config_digest'])
                                                   if transcribed else {}))
        if transitions and transitions.accepted:
            audit['vocal_strum_transitions'] = transitions.commit(fixed,replaced)
            fixed_ids = {n['id'] for n in fixed}
            occupied = _merge(protected_spans+[(n['start_tick'],n['end_tick']) for n in fixed])
        if transcribed:
            voice_policy.update({k:audit[k] for k in gates.FIELDS})
            gate = audit['effective_gate']
            intervals = {k:_clip(gate[k],protected if k=='allowed_onset_intervals' else occupied,clock) for k in GATES}
            texture_allowed = _clip(gate['texture_onset_intervals'],protected,clock)
        pure = audit['pure_strum_sections']
        g['pure_strum_sections'] = deepcopy(pure)
        if pure:
            ranges = _merge((s['start_tick'],s['end_tick']) for s in pure)
            texture_allowed = _clip(texture_allowed,ranges,clock)
            fills = {i for section in pure for i in section.get('fill_ids',())}
            leads = [n for n in leads if n['id'] in fills or not containing(pure,n['start_tick'])]
            strums = {t:e for t,e in strums.items() if not containing(pure,t)}
            strums.update((e['start_tick'],e) for e in actions)
            g['default_pattern_actions'] = sorted([*g.get('default_pattern_actions',()),*actions],
                                                 key=lambda e:e['start_tick'])
            # 保留第一遍的旋律八度、弦品和重音。第二遍在已定的发声弦之间重新求把位。
            if not frozen:
                positions = plan_positions(g,clock,fixed+sweeps,leads,bars,preserve_leads=True)
    if frozen and any(n['id'] not in frozen['leads'] for n in leads):
        raise ValueError('主旋律缺少冻结把位')
    for n in leads:
        n['chord_id']=(containing(chords,n['start_tick']) or {}).get('chord_id')
    activity = (_clip(gate['texture_activity_intervals'],protected,clock)
                if gate.get('source_bindings') and 'texture_activity_intervals' in gate else None)
    changes = {}
    if enhanced and (repeat_plan or {}).get('blocks'):
        from guitar_repeat_variants import printed_measure_sources
        printed = printed_measure_sources(repeat_plan)
        jumps = [b['start_tick'] for i, b in enumerate(bars, 1) if i > 1
                 and printed.get(i, i) != printed.get(i-1, i-1)+1]
        gate_for_texture = dict(gate, jump_ticks=jumps)
    else:
        gate_for_texture = gate
    beds = []
    if shared_plan and gate['foreground_phrases']:
        from instrumental_fingerstyle_v2 import foreground_backing
        # 短音让位。长持音只占据实际发声弦，在其他弦上恢复录音中的分解节奏。
        holes = [(n['start_tick']+120,n['end_tick']) for p in gate['foreground_phrases']
                 for n in p['events'] if 120<n['end_tick']-n['start_tick']<=480]
        texture_allowed = _clip(texture_allowed,_merge(holes),clock)
        beds = foreground_backing(g,clock,bars,chords,positions,leads,fixed,backing,snapshot,
                                  gate,texture_allowed,changes)
    placed = fixed+leads
    if texture_allowed:
        placed = add_texture(g,bars,leads,fixed+beds,texture_allowed,chords,positions,clock,
                             {t:e for t,e in strums.items() if e.get('pattern_id')!=pure_strum.PATTERN},
                             activity=activity,source_attacks=gate.get('texture_attacks',()),
                             ringout=intervals['ringout_intervals'],rests=rests,
                             inner_voices=ir.get('inner_voices',()), bass_voice=ir.get('bass_voice', ()),
                             enhancement=(dict(ir=ir, gate=gate_for_texture, pure=audit.get('pure_strum_sections', ()),
                                               changes=changes) if enhanced else None))
    g['notes']=sorted(placed+sweeps,key=lambda n:n['start_tick'])
    g['hand_positions']=positions
    groups=defaultdict(list)
    for n in g['notes']:
        if n['id'] not in fixed_ids:
            duration = n['end_tick'] - n['start_tick']
            recorded_picking = (accompaniment.uses_v310_plan(accompaniment_policy_version) and 'source_picking_ref' in n
                                or accompaniment.uses_v311_plan(accompaniment_policy_version) and 'source_recovery_ref' in n)
            if not recorded_picking and (duration < 120 or (duration % 120 and n.get('source')!='instrumental_pure_strum')):
                raise ValueError(f"新编音符 {n['id']} 的时值 {duration} 不在十六分网格上")
            groups[n['start_tick']].append(n)
    original_barres = deepcopy(g.get('finger_barres'))
    if voice_policy.get('finger_policy_version'):
        from guitar_finger_continuity import solve_continuous_fingerings
        generated = {n['id'] for group in groups.values() for n in group if not n.get('default_action_id')}
        if frozen:
            generated.difference_update(frozen['leads'])
        if changes:
            from instrumental_fingerstyle_v2 import solve_texture
            solve_texture(g, vocal, generated, changes, solve_continuous_fingerings)
        else:
            solve_continuous_fingerings(g, vocal, scopes=generated)
    else:
        # Historical v3 / v3.1 evidence bound the old per-onset finger numbers.
        for t,new in groups.items():
            sounding=[n for n in g['notes'] if n['start_tick']<=t<n['end_tick']]
            fingers=grip_info({n['string']:fret_at(n,g,t) for n in sounding})['fingers']
            for n in new:
                n['finger']=fingers.get(n['string'],0)
    old_events=g.get('attack_events',[])
    _events(g,bars,fixed_ids,strums,old_events)
    original_digest=work['harmony_v2'].get('digest')
    diagrams=deepcopy(g.get('fingering_diagrams',[]))
    suggestions=work['harmony_v2'].get('capo_suggestions',[])
    nc=_nc(work,rests,clock,trim_fragments=enhanced and accompaniment.uses_nc_fragment_trim(voice_policy[accompaniment.KEY]))
    _refresh_guides(work)
    physical=validate_playability(g,clock)
    if not physical['valid']:
        raise ValueError('吉他物理校验失败 '+str(physical['errors'][:8]))
    note_ticks={n['id']:n['start_tick'] for n in g['notes']}
    if any(note_ticks.get(i)!=e['start_tick'] for e in g['attack_events'] for i in e.get('note_ids',())):
        raise ValueError('右手动作包含脱离当前拨弦时刻的音符')
    old_ticks = {n['start_tick'] for n in replaced}
    digest_material = [binding_digest, gate, melody, voice_policy] if voice_policy else [binding_digest, gate, melody]
    evidence=dict(input_binding_digest=binding_digest,gate=gate,melody=melody,evidence_mode=evidence_mode,
                  digest=_digest(digest_material), **voice_policy)
    replay=dict(notes=replaced,events=[e for e in original_events if e['start_tick'] in old_ticks],
                chords=nc,harmony_digest=original_digest,evidence=evidence)
    if original_barres != g.get('finger_barres'):
        replay['finger_barres'] = original_barres
    if nc:
        replay.update(diagrams=diagrams,suggestions=suggestions)
    diagnostics=[dict(id=n['id'],source_start_seconds=n.get('source_attack_seconds'),
                      source_end_seconds=n.get('source_end_seconds',clock.seconds(n['end_tick'])),
                      source_pitch_midi=n.get('source_request_pitch_midi'),melody_accent=n.get('melody_accent',False),
                      **{k:n[k] for k in ('polyphonic_event_id','stream_mode','source_backend',
                                        'rescue_verified','rescue_reason',*accompaniment.MOTIF_FIELDS)
                         if k in n and (k not in accompaniment.MOTIF_FIELDS or n.get('motif_id'))},
                      **{k:n[k] for k in ('role','start_tick','end_tick','string','fret','pitch_midi','velocity')})
                 for n in g['notes'] if n['id'] not in fixed_ids]
    policy = POLICY if voice_policy else dict(POLICY, polyphonic_engine='v3')
    if voice_policy.get('voice_policy_version') in ('3.2','3.3'):
        policy = dict(policy, polyphonic_engine='v'+voice_policy['voice_policy_version'])
    report=dict(version=VERSION,policy=policy,status='rebuilt',evidence_mode=evidence_mode,
                voice_policy_version=voice_policy.get('voice_policy_version', '3'),
                gate_digest=_digest([gate['digest'],intervals]),
                bindings=dict(audio=gate.get('source_bindings'),melody=melody.get('bindings')),
                melody_digest=melody['digest'],diagnostics=diagnostics,merged_protected_unisons=merged,
                dropped_leads=dropped_leads,evidence_digest=evidence['digest'],**intervals,
                protected_note_ids=sorted(n['id'] for n in fixed),physical=physical,
                strum_groups=[dict(start_tick=e['start_tick'],note_ids=e['note_ids'],
                                   **({k:e[k] for k in ('id','direction','strings','pattern_id','source_scope',
                                                        'action_span_ticks')} if e.get('pattern_id')==pure_strum.PATTERN
                                      else {})) for e in g['attack_events']
                              if e.get('kind')=='strum' and e.get('note_ids') and not e.get('transition_section_id')
                              and containing(sections,e['start_tick'])],result_harmony_digest=work['harmony_v2']['digest'])
    if transcribed:
        sources = {e['id']:e for e in actions}
        for group in report['strum_groups']:
            if group.get('pattern_id')==pure_strum.PATTERN:
                action = sources[group['id']]
                group.update(section_id=action['section_id'],chord_id=action['chord_id'],
                             effective_gate_digest=audit['effective_gate_digest'])
    report.update(audit)
    if enhanced:
        report[accompaniment.KEY] = voice_policy[accompaniment.KEY]
    report['digest']=_digest(report)
    g[NAME]={k:deepcopy(report[k]) for k in ('version','policy','digest','gate_digest','bindings','rest_intervals',
                                           'evidence_digest')}
    if enhanced:
        g[NAME][accompaniment.KEY] = voice_policy[accompaniment.KEY]
    if audit:
        g[NAME]['pure_strum_policy_version'] = audit['pure_strum_policy_version']
        if 'pure_strum_config_digest' in audit:
            g[NAME]['pure_strum_config_digest'] = audit['pure_strum_config_digest']
    if transcribed:
        g[NAME].update(effective_gate_digest=audit['effective_gate_digest'],
                       gate_adjustments_digest=audit['gate_adjustments_digest'])
    if 'technique_policy_version' in voice_policy:
        g[NAME]['technique_policy_version'] = voice_policy['technique_policy_version']
    report['replay']=replay
    work[NAME]=report
    work['harmony_v2']['source_digest']=source_digest(work)
    if (not _restored and old and old==report and work['harmony_v2']['source_digest']==source_digest(project)
            and project['harmony_v2'].get('source_digest')==work['harmony_v2']['source_digest']):
        return project[NAME]
    if work.get('guitar_performance_edition',{}).get('source')!=work['harmony_v2']['source_digest']:
        work.pop('guitar_performance_edition',None)
    work.pop('instrumental_rhythm_v2',None)
    project.update(work)
    for k in ('instrumental_rhythm_v2','guitar_performance_edition'):
        if k not in work:
            project.pop(k,None)
    return report
