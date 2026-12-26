"""Arrange a monophonic source over held strings, then add optional approved chord tones."""
from array import array
from bisect import bisect_right
from collections import defaultdict
from functools import lru_cache
from math import inf
from operator import itemgetter
from time import perf_counter

from accompaniment_arrange import TUNING, grip_info
from guitar_capo import capo_at, fret_at
from guitar_rhythm_beams import beat_origin, beat_ticks
from accompaniment_policy import motif_pitches, uses_precise_plan, uses_v311_plan, verified_motif


def containing(rows, tick):
    return next((r for r in rows if r['start_tick'] <= tick < r['end_tick']), None)


def pulse(bar):
    beat = beat_ticks(bar['meter'])
    return beat, beat_origin(bar['start_tick'], bar['end_tick'], beat, bar.get('pickup'))


def phrase_and_accent(notes, bars):
    starts = [b['start_tick'] for b in bars]
    last = None
    phrase = 0
    for i, n in enumerate(notes):
        tick = n['start_tick']
        bar = bars[bisect_right(starts, tick)-1]
        beat, origin = pulse(bar)
        p = n['source_request_pitch_midi']
        breath = tick - last['end_tick'] if last else 0
        if (not last or n['section_id'] != last['section_id'] or breath >= beat
                or (breath >= beat/2 and bar['start_tick'] > last['start_tick'])
                or abs(p-last['source_request_pitch_midi']) >= 12):
            phrase += 1
        down = (tick-origin) % beat == 0
        apex = i > 0 and i+1 < len(notes) and p > max(last['source_request_pitch_midi'],
                                                       notes[i+1]['source_request_pitch_midi'])
        length = min(1., (n['end_tick']-tick)/beat)
        strength = .46*n['onset_strength'] + .21*n['relative_peak'] + .10*length + .12*down + .11*apex
        accent = strength >= .57
        n.update(phrase_id=n['phrase_id'] if verified_motif(n) else phrase, melody_accent=accent,
                 velocity=n.get('source_velocity', round((94 + 19*strength) if accent else (73 + 28*strength))))
        last = n


@lru_cache(maxsize=2048)
def _positions(strings, cap):
    hand = dict(strings)
    if len(hand) != len(strings) or any(f < 0 for f in hand.values()) or grip_info(hand) is None:
        return ()
    positive = [f for f in hand.values() if f]
    return tuple(range(max(1, max(positive, default=1)-5), min(positive, default=cap)+1))


@lru_cache(maxsize=1024)
def _choices(source, capo, limit):
    return tuple((open_pitch+capo+f, s, f) for s, open_pitch in TUNING.items()
                 for f in range((source-open_pitch-capo) % 12, limit+1, 12))


def _foreground_hand_cost(lead, choice, capo):
    pitch, string, fret = choice
    lower = lead.get('foreground_bass_pitches', ())
    missed = sum(not any(s != string and p <= pitch - 5 and (not f or not fret or abs(fret - f) <= 4)
                         for p, s, f in _choices(source, capo, 5)) for source in lower)
    return .8 * max(0, fret - 5) + (1.55 * max(0, fret - 5) + 12 * missed / len(lower) if lower else 0)


@lru_cache(maxsize=32768)
def _pitch_cost(current, previous, source, previous_source):
    pitch, string, fret = current
    target = min(65, max(54,source))
    cost = .21*abs(pitch-target) + .19*fret + .94*max(0, fret-4) + .4*max(0,3-string)
    # Reserve the two bass strings for the accompaniment when the source sits in the upper voice.
    # A real descending leap can still enter that register as part of a coherent phrase.
    cost += .85*max(0,min(57,source)-pitch)
    cost += .1*abs(source-pitch)/12
    if previous_source is not None and previous:
        delta = source-previous_source
        played = pitch-previous[0]
        mismatch = abs(played-delta)//12
        cost += mismatch*(240 if abs(delta)<=4 else 5 if abs(delta)<12 else .9)
        if not delta and played:
            cost += 240
        cost += .2*abs(string-previous[1])
    return cost


def _return_fret_cost(origin, passing, final, elapsed, rate):
    """Cost of reversing a large finger excursion on one string in a short slot."""
    if not origin or not passing or not (origin[1] == passing[1] == final[1]):
        return 0.
    outward, back = passing[0]-origin[0], final[0]-passing[0]
    if outward*back >= 0 or min(abs(outward),abs(back)) < 6:
        return 0.
    return 24 + 3*max(0,abs(back)-rate*elapsed)


def _motif_shapes(guitar, leads, limit, *, precise=False):
    by_capo = defaultdict(list)
    for n in leads:
        if verified_motif(n):
            by_capo[capo_at(guitar,n['start_tick'])].append(n)
    targets = {}
    for capo, group in by_capo.items():
        def shapes(src):
            return _choices(src,capo,limit)
        def best_shape(src, pitch):
            return min((c for c in shapes(src) if c[0] == pitch),key=lambda c:(c[2],c[1]))
        def cost(src, pitch):
            fret = best_shape(src,pitch)[2]
            return abs(src-pitch)/12 + .2*fret + .35*max(0,fret-5) + .65*max(0,53-pitch)
        rows = [dict(n,source_pitch_midi=n['source_request_pitch_midi']) for n in group]
        pitches = motif_pitches(rows, lambda s:{x[0] for x in shapes(s)}, cost, precise=precise)
        for row in rows:
            targets[row['start_tick']] = best_shape(row['source_pitch_midi'],pitches[id(row)])
    return targets


def plan_positions(guitar, clock, fixed, leads, bars, *, profile=None, profile_sections=(),
                   preserve_leads=False, voice_policy_version="3.1", precise=False):
    """Shortest path at every attack, release and capo change; retained history crosses phrases."""
    if profile is not None:
        profile_started = perf_counter()
        section_stats = [{**s, 'elapsed_seconds':0., 'peak_states':0, 'traced_states':0, 'ticks':0,
                          'lead_count':0} for s in sorted(profile_sections,key=lambda r:r['start_tick'])]
        profile.update(elapsed_seconds=0.,peak_states=0,traced_states=0,ticks=0,lead_count=len(leads),
                       sections=section_stats)
        section_index = 0
    if not preserve_leads:
        phrase_and_accent(leads, bars)
    if not fixed and not leads:
        return []
    fixed_starts, fixed_ends = defaultdict(list), defaultdict(list)
    for n in fixed:
        fixed_starts[n['start_tick']].append(n)
        fixed_ends[n['end_tick']].append(n['id'])
    by_tick = {n['start_tick']:n for n in leads}
    frozen_leads = [n for n in fixed if n.get('role')=='instrumental_melody'
                    and n.get('source_request_pitch_midi') is not None and n.get('source_attack_seconds') is not None]
    sequence = sorted([*frozen_leads,*leads],key=lambda n:n['start_tick'])
    fixed_neighbors = defaultdict(list)
    for a,b in zip(sequence,sequence[1:]):
        if not 0 < b['source_attack_seconds']-a['source_attack_seconds'] <= 1.5:
            continue
        if a.get('section')!=b.get('section'):
            continue
        for free,locked in ((a,b),(b,a)):
            if free['start_tick'] in by_tick and locked['start_tick'] not in by_tick:
                delta = free['source_request_pitch_midi']-locked['source_request_pitch_midi']
                if abs(delta)<=4:
                    fixed_neighbors[free['start_tick']].append(locked['pitch_midi']+delta)
    # A passing note may cross a register and return within a beat. Keep the earlier
    # placement until the corresponding repeated pitch or neighbouring scale step arrives.
    remember_until = {}
    recall = defaultdict(list)
    rapid_return = {}
    for start, passing, end in zip(leads, leads[1:], leads[2:]):
        if any(verified_motif(n) for n in (start,passing,end)):
            continue
        elapsed = clock.seconds(end['start_tick']) - clock.seconds(passing['start_tick'])
        if (start['section_id'] == passing['section_id'] == end['section_id'] and 0 < elapsed <= .25
                and abs(end['source_request_pitch_midi']-start['source_request_pitch_midi']) <= 4):
            rapid_return[end['start_tick']] = (start['start_tick'], elapsed)
            remember_until[start['start_tick']] = end['start_tick']
    remember_strings = {start for start,_ in rapid_return.values()}
    for i,n in enumerate(leads):
        for other in leads[i+2:i+5]:
            if verified_motif(n) or verified_motif(other):
                break
            if other['section_id']!=n['section_id'] or other['source_attack_seconds']-n['source_attack_seconds']>1.6:
                break
            delta = other['source_request_pitch_midi']-n['source_request_pitch_midi']
            if abs(delta)<=4 and abs(leads[i+1]['source_request_pitch_midi']-n['source_request_pitch_midi'])>=5:
                recall[other['start_tick']].append((n['start_tick'],delta))
                remember_until[n['start_tick']]=other['start_tick']
    capos = {r['start_tick'] for r in guitar.get('configuration',{}).get('capo_segments',())}
    ticks = sorted(set(by_tick) | {n['end_tick'] for n in leads} | set(fixed_starts) | set(fixed_ends) | capos)
    active, last_lead, last_tick, last_capo = {}, None, None, None
    # Each key retains the preceding melody placement and the current fretting-hand position.
    costs = {(None,1,()):0.}
    history = []
    limit = min(12, guitar.get('configuration',{}).get('maximum_fret',12))
    shapes = _motif_shapes(guitar,leads,limit,precise=precise) if voice_policy_version == '3.3' else {}
    rate = min(24, guitar.get('configuration',{}).get('maximum_position_change_frets_per_second',24))
    for t in ticks:
        if profile is not None:
            tick_started = perf_counter()
        for ident in fixed_ends[t]:
            active.pop(ident)
        active.update((n['id'],n) for n in fixed_starts[t])
        held = tuple((n['string'],fret_at(n,guitar,t)) for n in active.values())
        capo = capo_at(guitar,t)
        lead = by_tick.get(t)
        options = _choices(lead['source_request_pitch_midi'],capo,limit) if lead else None
        if lead and preserve_leads:
            options = ((lead['pitch_midi'],lead['string'],lead['fret']),)
        second = clock.seconds(t)
        dt = second-clock.seconds(last_tick) if last_tick is not None else None
        keep_history = last_lead and second-last_lead['source_attack_seconds']<=1.6
        sounding = lead or (last_lead if last_lead and t < last_lead['end_tick'] else None)
        remember = lead and t in remember_until
        same_region = (lead and last_lead and last_lead['section_id']==lead['section_id']
                       and lead.get('motif_id') == last_lead.get('motif_id'))
        previous_source = last_lead['source_request_pitch_midi'] if same_region else None
        source_pitch = lead['source_request_pitch_midi'] if lead else None
        same_phrase = same_region and lead['phrase_id']==last_lead['phrase_id']
        retain_choice = sounding or not active or keep_history
        prior_refs = recall.get(t,())
        return_ref = rapid_return.get(t)
        expected_pitches = fixed_neighbors.get(t,())
        # Constraints on held strings and the capo depend on the destination note.
        available_positions = {}
        foreground_cost = {}
        for choice in options if lead else {state[0] for state in costs}:
            strings = held
            if sounding:
                p,s,_ = choice
                rel = p-TUNING[s]-capo
                if not 0 <= rel <= limit:
                    available_positions[choice] = ()
                    continue
                strings += ((s,rel),)
            available_positions[choice] = _positions(strings,20)
            if lead and 'source_velocity' in lead:
                foreground_cost[choice] = _foreground_hand_cost(lead, choice, capo)
        # A movement depends on the previous and next hand positions only.
        motion = {}
        next_hands = {pos for positions in available_positions.values() for pos in positions}
        for hand in {state[1] for state in costs}:
            moves = {}
            for pos in next_hands:
                distance = abs(pos+capo-hand-last_capo) if dt is not None else 0
                if dt is None or distance <= rate*dt + 1.e-6:
                    moves[pos] = distance*.28
            motion[hand] = moves
        memory_at_tick = {}
        step = {}
        trace = {}
        for parent, ((old, hand, memory), cost) in enumerate(costs.items()):
            if memory not in memory_at_tick:
                kept = tuple((q,p) for q,p in memory if remember_until[q]>t)
                memory_at_tick[memory] = kept, dict(memory) if prior_refs or return_ref else {}
            kept, prior_pitches = memory_at_tick[memory]
            moves = motion[hand]
            for choice in options if lead else (old,):
                positions = available_positions[choice]
                if not positions:
                    continue
                c = cost
                if lead:
                    if lead.get('foreground_id'):
                        pitch,string,fret = choice
                        c += 8*abs(pitch-source_pitch)/12 + 5*max(0,string-2) + .08*fret
                        c += foreground_cost.get(choice, 0.)
                    elif t in shapes:
                        target = shapes[t]
                        # Feasibility (occupied strings, span and speed) always wins.
                        # Give a turn more latitude than the recurring main attack.
                        penalty = 120 if lead['motif_role'] == 'primary_attack' else 12
                        c += (penalty*abs(choice[0]-target[0])/12 + 4*(choice[1]!=target[1])
                              + .12*choice[2] + .7*max(0, choice[2]-6))
                    else:
                        c += _pitch_cost(choice, old, source_pitch, previous_source)
                    # A high phrase often needs one octave of transposition.
                    # Prefer a reachable treble string to dropping a second octave.
                    if voice_policy_version in ("3.2","3.3") and source_pitch-choice[0] >= 24:
                        c += .5 * ((source_pitch-choice[0])//12 - 1)
                    if same_phrase and old and t not in shapes:
                        delta = source_pitch - previous_source
                        played = choice[0] - old[0]
                        if voice_policy_version in ("3.2","3.3") and 5 <= abs(delta) <= 9 and played != delta:
                            c += 30 + 180 * (played * delta < 0)
                        c += 4*abs((choice[0]-source_pitch) - (old[0]-previous_source))/12
                    for ref,delta in prior_refs:
                        if ref in prior_pitches:
                            c += (46 if not delta else 24)*abs(choice[0]-prior_pitches[ref][0]-delta)/12
                    if return_ref and old:
                        ref,elapsed = return_ref
                        c += _return_fret_cost(prior_pitches.get(ref), old, choice, elapsed, rate)
                    for expected in expected_pitches:
                        c += 280*abs(choice[0]-expected)/12
                retain = choice if retain_choice else None
                next_memory = (kept+((t,(choice[0],choice[1] if t in remember_strings else 0)),)
                               if remember else kept)
                for pos in positions:
                    if pos not in moves:
                        continue
                    key = (retain,pos,next_memory)
                    value = c + moves[pos] + (pos*.006 if lead else 0.)
                    if value < step.get(key,inf):
                        step[key] = value
                        trace[key] = parent
        if not step:
            raise ValueError(f'第 {t} tick 的持续占弦、手跨或换把速度没有可行路径')
        # Both maps insert the same keys in the same order. Store only the
        # predecessor index and the printed placement from each past state.
        history.append((t,tuple(key[0] for key in step) if lead else (),
                        bytes(key[1] for key in step),array('I',trace.values())))
        if profile is not None:
            count = len(step)
            elapsed = perf_counter()-tick_started
            profile['peak_states'] = max(profile['peak_states'],count)
            profile['traced_states'] += count
            profile['ticks'] += 1
            while section_index<len(section_stats) and t>=section_stats[section_index]['end_tick']:
                section_index += 1
            if section_index<len(section_stats) and t>=section_stats[section_index]['start_tick']:
                stats = section_stats[section_index]
                stats['elapsed_seconds'] += elapsed
                stats['peak_states'] = max(stats['peak_states'],count)
                stats['traced_states'] += count
                stats['ticks'] += 1
                stats['lead_count'] += int(lead is not None)
        costs, last_tick, last_capo = step,t,capo
        if lead:
            last_lead = lead
    index = min(enumerate(costs.values()),key=itemgetter(1))[0]
    positions = []
    for t,locations,hands,parents in reversed(history):
        pos = hands[index]
        if locations:
            p,s,f = locations[index]
            by_tick[t].update(pitch_midi=p,string=s,fret=f,hand_position=pos,
                              octave_adjustment=p-by_tick[t]['source_request_pitch_midi'])
        positions.append(dict(tick=t,position=pos))
        index = parents[index]
    if profile is not None:
        profile['elapsed_seconds'] = perf_counter()-profile_started
    return positions[::-1]


def _texture_slots(bars, leads, chords, strums):
    """Use the real pickup, beat groups and the final chord changes as landmarks."""
    slots, signatures = {}, {}
    starts = [n['start_tick'] for n in leads]
    for bar in bars:
        a,z = bar['start_tick'],bar['end_tick']
        beat,origin = pulse(bar)
        local = leads[bisect_right(starts,a-1):bisect_right(starts,z-1)]
        grips = [c for c in chords if a<c['end_tick'] and c['start_tick']<z]
        if len(local)>=2:
            reference = local[0]['source_request_pitch_midi']
            contour = tuple((n['start_tick']-a,n['source_request_pitch_midi']-reference) for n in local)
            shapes = tuple((max(a,c['start_tick'])-a,min(z,c['end_tick'])-a,c['grip_id'],c['capo']) for c in grips)
            signatures[a] = (tuple(bar['meter']),z-a,contour,shapes)
        eighth = min(beat,240)
        times = set(range(a+((origin-a)%eighth),z,eighth))
        times.update(n['start_tick'] for n in local if n['melody_accent'])
        times.update(c['start_tick'] for c in grips if a<=c['start_tick']<z)
        times.update(t for t in strums if a<=t<z)
        for t in sorted(times):
            if (t-a)%120:
                continue
            phase = (t-origin)//beat
            on_beat = (t-origin)%beat==0
            num,den=bar['meter']
            middle_pulse=(num==4 and den==4 and phase==2) or (den==8 and num%6==0 and phase==num//6)
            strong = (t==a or any(t==c['start_tick'] for c in grips) or
                      (on_beat and (phase==0 or middle_pulse)))
            slots[t] = (bar,beat,(t-origin)//eighth,on_beat,strong)
    return slots,signatures


def _bass_release(t, beat, interval, chord, chords, ringout, ceiling):
    """Carry an attacked bass into an adjacent decay while its sounding chord remains valid."""
    start = interval['end_tick']
    if start>t+2*beat:
        return min(ceiling,start,t+beat)
    tail = next((r for r in ringout if r['start_tick']==start and r['section_id']==interval['section_id']),None)
    if not tail:
        return min(ceiling,start,t+beat)
    end = min(ceiling,tail['end_tick'])
    chord_end = chord['end_tick']
    # Consecutive measures may hold the same chord without another downstroke.
    for next_chord in chords:
        if next_chord['start_tick']<chord_end:
            continue
        if next_chord['start_tick']!=chord_end or chord_end>=end:
            break
        if any(next_chord.get(k)!=chord.get(k) for k in ('grip_id','capo','bass_pc','root_pc','quality')):
            break
        chord_end = next_chord['end_tick']
    return min(chord_end,end)


def _texture_phrases(bars, activity, rests, attacks, leads, clock):
    """Choose one subdivision for each connected run of independently articulated notes."""
    scopes=[]
    for bar in bars:
        meter=tuple(bar['meter'])
        left,right=bar['start_tick'],bar['end_tick']
        if scopes and scopes[-1][2]==meter and scopes[-1][1]==left:
            scopes[-1]=(scopes[-1][0],right,meter)
        else:
            scopes.append((left,right,meter))
    pulses=sorted([*attacks,*(clock.tick(n['source_attack_seconds']) if 'source_attack_seconds' in n
                              else n['start_tick'] for n in leads)])
    phrases=[]
    for left,right,meter in scopes:
        beat=beat_ticks(meter)
        regions=[]
        for zone in activity:
            a,z=max(left,zone['start_tick']),min(right,zone['end_tick'])
            if a>=z:
                continue
            owner=zone['section_id']
            if (regions and regions[-1][2]==owner and a-regions[-1][1]<=beat
                    and not any(regions[-1][1]<r['end_tick'] and r['start_tick']<a for r in rests)):
                regions[-1]=(regions[-1][0],max(regions[-1][1],z),owner)
            else:
                regions.append((a,z,owner))
        for a,z,_ in regions:
            runs=[]
            for t in pulses[bisect_right(pulses,a-90):bisect_right(pulses,z+60)]:
                if runs and t-runs[-1][-1]<min(70,beat/6):
                    continue  # one onset heard by several tracks or selected as the lead
                if not runs or t-runs[-1][-1]>2*beat:
                    runs.append([])
                runs[-1].append(t)
            for run in runs:
                gaps=[b-a for a,b in zip(run,run[1:])]
                # Two intervening subdivisions are required. An isolated pickup or a
                # single ornament in a sequence of quarter notes cannot set the groove.
                short=sum(gap<=min(.78*beat,340) for gap in gaps)
                mode=('isolated' if not gaps else 'eighth' if short>=2 and 3*short>=len(gaps) else 'pulse')
                phrases.append(dict(start_tick=max(a,run[0]-beat/2),end_tick=min(z,run[-1]+beat),
                                    mode=mode))
    return phrases


def _playable_release(t, end, s, fret, pitch, role, adjacent, guitar, positions, pos_ticks, *, max_span=None):
    """Stop on the last complete sixteenth before a busy string, capo change or incompatible hand."""
    for change in guitar.get('configuration',{}).get('capo_segments',()):
        if t<change['start_tick']<end:
            end=change['start_tick']
            break
    probes={t}
    probes.update(p for p in pos_ticks[bisect_right(pos_ticks,t):bisect_right(pos_ticks,end-1)])
    probes.update(n['start_tick'] for n in adjacent if t<n['start_tick']<end)
    for q in sorted(probes):
        group = [n for n in adjacent if n['start_tick']<=q<n['end_tick']]
        position = positions[max(0,bisect_right(pos_ticks,q)-1)]['position'] if positions else 1
        conflict = any(n['string']==s or n['pitch_midi']==pitch or
                       (role=='bass' and n['pitch_midi']<pitch) or
                       (role=='harmony' and n.get('role')=='bass' and n['pitch_midi']>=pitch) for n in group)
        if conflict or (fret and not position<=fret<=position+5):
            end=q
            break
        hand={n['string']:fret_at(n,guitar,q) for n in group}
        hand[s]=fret
        pressed = [f for f in hand.values() if f > 0]
        if grip_info(hand) is None or max_span is not None and pressed and max(pressed) - min(pressed) > max_span:
            end=q
            break
    return t+120*((end-t)//120)


def foreground_backing(guitar,clock,bars,chords,positions,leads,fixed,backing,snapshot,gate,allowed,changes):
    """在前景已占用的弦与手位之外，每格优先恢复一个有来源的真实拨弦。"""
    from accompaniment_plan_v39 import event_rows, onset_slot
    from accompaniment_plan_v310 import FINE_GRID, onset_slot as precise_slot
    from accompaniment_plan_v38 import allowed as open_at, backing_limit
    from accompaniment_policy import uses_v312_plan
    held = [n for n in leads if n.get('foreground_id') and n['end_tick']-n['start_tick']>480]
    if not held:
        return []
    candidates = defaultdict(list)
    plan = snapshot['plan']
    noisy = set(plan.get('replaced_noisy_ids', ()))
    attacks = set(plan['attacks']) - noisy
    confirmed = {}
    protocol8 = uses_v311_plan(snapshot.get('version'))
    portable = uses_v312_plan(snapshot.get('version'))
    if protocol8:
        confirmed = {(r['observation_ref'], 'guitar'): r['start_tick'] for r in plan['guitar_onsets']}
        confirmed.update(((r['observation_ref'], r['family']), r['start_tick']) for r in plan['bar_alignments'])
    for n in backing:
        t, ref = n['start_tick'], n['source_melody_id']
        if protocol8:
            if ref in noisy or any(ref == f'observation/{ident}' for ident in noisy):
                continue
            if precise_slot(gate,clock,round(n['source_attack_seconds']*1e6),t,grid=FINE_GRID,bounds=(t,t+1)) != t:
                continue
        candidates[t].append((n['source_request_pitch_midi'],ref,n['source_attack_seconds']))
    for n in event_rows(snapshot,clock):
        if n['family'] not in ('guitar','bass','piano') or n['id'] not in attacks:
            continue
        slot = confirmed.get((n['id'], n['family']))
        t = round(n['start_tick']/120)*120 if slot is None else slot
        if uses_precise_plan(snapshot.get('version')):
            if slot is None:
                t = onset_slot(gate,clock,n['start_us'],t)
            else:
                t = precise_slot(gate, clock, n['start_us'], t, grid=FINE_GRID, bounds=(t, t + 1))
            if t is None:
                continue
        if containing(held,t):
            candidates[t].append((n['pitch'],'observation/'+str(n['id']),n['start_us']/1e6))
    pos_ticks = [p['tick'] for p in positions]
    limit = min(12,guitar.get('configuration',{}).get('maximum_fret',12))
    output = []
    for t,rows in sorted(candidates.items()):
        melody = containing(held,t)
        if not melody or t==melody['start_tick'] or not open_at(gate['timeline_v38'],t):
            continue
        interval = containing(allowed,t)
        chord = containing(chords,t)
        bar = containing(bars,t)
        if (not interval or not bar or not chord or not chord.get('frets')
                or chord.get('sounding_name') in ('N.C.', 'N.C') or
                min(melody['end_tick'],interval['end_tick'],bar['end_tick'],chord['end_tick'])<t+120):
            continue
        if any(containing(gate.get(k,()),t) for k in ('ringout_intervals','rest_intervals','lead_opened_intervals')):
            continue
        adjacent = [n for n in fixed+leads if n['start_tick']<t+120 and n['end_tick']>t]
        if any(n['start_tick']==t for n in adjacent):
            continue
        cap = capo_at(guitar,t)
        ceiling = backing_limit(melody,t)
        choices = {}
        for index,(src,ref,seconds) in enumerate(rows):
            if src>melody['source_request_pitch_midi']-5:
                continue
            for p,string,fret in _choices(src,cap,limit):
                if p>ceiling or abs(src-p)>12 or (string,fret) in choices:
                    continue
                role = 'bass' if p<55 and string>=4 else 'harmony'
                if _playable_release(t,t+120,string,fret,p,role,adjacent,guitar,positions,pos_ticks,
                                     max_span=4 if portable else None)<t+120:
                    continue
                note = dict(id=f'inst38_under_{t}',start_tick=t,end_tick=t+120,string=string,fret=fret,
                            pitch_midi=p,role=role,velocity=62 if role=='bass' else 54,section=melody['section'],
                            chord_id=chord['chord_id'],source='instrumental_arrangement_v2',
                            instrumental_arrangement_v2=True,source_attack_seconds=seconds,
                            backing_source_id=ref,backing_pitch=src,under_foreground=melody['foreground_id'])
                cost = ((fret > 5,) if portable else ()) + (abs(src-p),int(t%480==0 and role!='bass'),index,fret)
                choices[string,fret] = cost,note
        if choices:
            options = [item[1] for item in sorted(choices.values(),key=lambda pair:pair[0])]
            note = options[0]
            output.append(note)
            change = changes.setdefault(bar['start_tick'],dict(end=bar['end_tick'],old={},new={}))
            change['new'][note['id']] = (False,options[1:])
    return output


def add_texture(guitar, bars, leads, fixed, allowed, chords, positions, clock, strums, *,
                activity=None, source_attacks=(), ringout=(), rests=(), inner_voices=(),
                bass_voice=(), enhancement=None):
    """Place the chord's bass and rotate free inner strings only where the sources support motion."""
    placed = fixed+list(leads)
    limit=min(12,guitar.get('configuration',{}).get('maximum_fret',12))
    lead_ticks=[n['start_tick'] for n in leads]
    by_melody=set(lead_ticks)
    fixed_ticks={n['start_tick'] for n in fixed}
    audible_ticks=sorted({*lead_ticks,*fixed_ticks})
    pos_ticks=[p['tick'] for p in positions]
    attack_seconds=sorted(source_attacks)
    source_ticks=[clock.tick(sec) for sec in attack_seconds]
    texture_leads = [n for n in leads if containing(allowed,n['start_tick'])]
    phrases=_texture_phrases(bars,activity or (),rests,source_ticks,texture_leads,clock)
    tails={(r['section_id'],r['start_tick']):r for r in ringout}
    slots, signatures=_texture_slots(bars,leads,chords,strums)
    motif_spans = [(m['start_tick'],m['end_tick']) for m in (enhancement or {}).get('ir',{}).get('motif_voices',())
                   if any(e.get('foreground') for e in m['events'])]
    inner_attacks = defaultdict(list)
    for voice in inner_voices:
        t = voice['start_seconds']
        chord = containing(chords,clock.tick(t))
        if chord:
            inner_attacks[(voice['section_id'],chord['chord_id'])].append((t,voice['pitch_midi'] % 12))
    for attacks in inner_attacks.values():
        attacks.sort()
    motifs={}
    last_string, repeats, last_t=None,0,None
    for t,(bar,beat,subdivision,on_beat,strong) in sorted(slots.items()):
        interval,chord=containing(allowed,t),containing(chords,t)
        if (not interval or not chord or not chord.get('frets') or t in fixed_ticks
                or containing(ringout,t) or containing(rests,t)):
            continue
        index=bisect_right(lead_ticks,t)-1
        lead=leads[index] if index>=0 else None
        sounding=lead if lead and t<lead['end_tick'] else None
        onset=sounding is not None and sounding['start_tick']==t
        sweep=t in strums
        evidence=containing(activity,t) if activity is not None else None
        tail=tails.get((interval['section_id'],interval['end_tick']))
        j=bisect_right(source_ticks,t)
        nearest=min(range(max(0,j-1),min(len(source_ticks),j+1)),
                    key=lambda k:abs(source_ticks[k]-t),default=None)
        near=nearest is not None and abs(source_ticks[nearest]-t)<=90
        if activity is not None:
            if not evidence:
                continue
            phrase=containing(phrases,t)
            if not phrase and (source_ticks or lead_ticks) and not sweep:
                continue
            density=phrase['mode'] if phrase else 'pulse'
            if (not sweep and ((density=='isolated' and not (onset or near)) or
                    (density!='eighth' and not (strong or on_beat or onset and near)))):
                continue
            if (not onset and not sweep and not near and source_ticks and tail
                    and interval['end_tick']-t<=beat and tail['end_tick']-tail['start_tick']>=beat):
                # A fading onset from the preceding beat may still be visible in the activity
                # envelope. A bar line alone cannot justify another attack before that breath.
                continue
        elif not (sounding or sweep):
            continue
        else:
            next_onset=lead_ticks[index+1] if index+1<len(lead_ticks) else float('inf')
            if (not (onset or sweep) and (not on_beat or not sounding or
                    sounding['end_tick']-t<=beat//2 and next_onset-sounding['end_tick']>=beat//2)):
                continue
        if last_t is not None:
            i=bisect_right(audible_ticks,last_t)
            # A melody attack at the previous pinch, at this slot or between the two
            # slots gives the picking hand a distinct action; only uninterrupted taps count.
            if (last_t in fixed_ticks or last_t in by_melody or i<len(audible_ticks) and audible_ticks[i]<=t
                    or any(last_t<r['end_tick']<=t for r in rests)):
                last_string,repeats=None,0
        cap=capo_at(guitar,t)
        strings=sorted(((int(s),f) for s,f in chord['frets'].items() if 0<=f<=limit),reverse=True)
        bass=next(((s,f) for s,f in strings if (TUNING[s]+cap+f)%12==chord['bass_pc']),None)
        inner=[sf for sf in strings if bass is None or sf[0]<bass[0]]
        rotation=subdivision%max(1,len(inner))
        inner=inner[rotation:]+inner[:rotation]
        pool=([bass] if bass and (strong or sweep) else [])+inner
        if any(a <= t < z for a,z in motif_spans):
            pool = [bass] if bass and strong and on_beat else []
        shape=signatures.get(bar['start_tick'])
        slot=shape,t-bar['start_tick']
        if shape and slot in motifs and not strong and not sweep:
            pool.sort(key=lambda sf:sf[0]!=motifs[slot])
        if inner_attacks:
            sec = clock.seconds(t)
            attacks = inner_attacks.get((interval['section_id'],chord['chord_id']),())
            left = bisect_right(attacks,(sec-.075,-1))
            right = bisect_right(attacks,(sec+.075,12))
            preferred = {pc for _,pc in attacks[left:right]}
            if preferred:
                pool.sort(key=lambda sf: (sf!=bass, (TUNING[sf[0]]+cap+sf[1])%12 not in preferred))
        ceiling=min(clock.total_ticks,next((r['start_tick'] for r in rests if r['start_tick']>t),clock.total_ticks))
        # A weak note may ring for its current eighth. At the end of an isolated activity
        # window give the player a real rest instead of extending the regular arpeggio.
        sustain_limit=tail['end_tick'] if tail and (near or onset) else interval['end_tick']
        ordinary_end=min(bar['end_tick'],chord['end_tick'],sustain_limit,t+min(beat,240),ceiling)
        if evidence:
            ordinary_end=min(ordinary_end,evidence['end_tick'])
        bass_end=min(ceiling,chord['end_tick'],interval['end_tick'],t+beat)
        if strong and evidence:
            bass_end=_bass_release(t,beat,interval,chord,chords,ringout,ceiling)
            # A gap in measured activity before the tail is a breath.
            if (not tail or not (near or onset)) and evidence['end_tick']<interval['end_tick']:
                bass_end=min(bass_end,evidence['end_tick'])
        horizon=max(bass_end,ordinary_end)
        adjacent=[n for n in placed if n['start_tick']<horizon and t<n['end_tick']]
        group=[n for n in adjacent if n['start_tick']==t]
        chosen=[]
        for s,f in pool:
            p=TUNING[s]+cap+f
            role='bass' if (s,f)==bass else 'harmony'
            if not sweep and s==last_string and repeats>=2:
                continue
            if sounding and sounding.get('foreground_id') and p>sounding['pitch_midi']-5:
                continue
            if role=='harmony' and sounding and p>sounding['pitch_midi'] and not sweep:
                continue
            end=_playable_release(t,bass_end if role=='bass' else ordinary_end,s,f,p,role,
                                  adjacent,guitar,positions,pos_ticks)
            if end-t<120:
                continue
            # A measured attack on this grid supports slightly more weight than a connecting eighth.
            velocity=78 if role=='bass' else 54+int(on_beat)*3+int(near)*3+(subdivision%3)
            n=dict(id=f'inst2_bed_{t}_{s}',start_tick=t,end_tick=end,string=s,fret=f,pitch_midi=p,
                   role=role,velocity=velocity,section=interval['section'],chord_id=chord['chord_id'],
                   source_attack_seconds=clock.seconds(t),source='instrumental_arrangement_v2',
                   instrumental_arrangement_v2=True)
            if evidence:
                n['texture_activity_ticks']=[evidence['start_tick'],evidence['end_tick']]
                n['texture_subdivision']=density
            if near:
                n['source_texture_attack_seconds']=attack_seconds[nearest]
            chosen.append(n)
            adjacent.append(n)
            if not sweep or len(group)+len(chosen)>=6:
                break
        placed.extend(chosen)
        if chosen:
            last_t=t
            if len(chosen)>1 or onset:
                last_string,repeats=None,0
            else:
                s=chosen[0]['string']
                repeats=repeats+1 if last_string==s else 1
                last_string=s
            if shape:
                motifs.setdefault(slot,chosen[0]['string'])
    if enhancement:
        _complete_texture(guitar, placed, fixed, slots, allowed, chords, positions, clock,
                          strums, bass_voice, **enhancement)
    return placed

def reconcile_section_handover(bar, section, placed, ceiling):
    """只在第一拍整段无声时返回交界低音的网格终点。"""
    t = bar['start_tick']
    end = section['end_tick']
    if not t < end < bar['end_tick'] or any(
            n['start_tick'] < min(end, t + pulse(bar)[0]) and t < n['end_tick'] for n in placed):
        return None
    return t + (min(end, ceiling) - t) // 120 * 120


def _bass_intent(voices, sid, chord, t, clock):
    return any(v['section_id'] == sid and chord['start_tick'] <= x < chord['end_tick']
               and abs(x - t) <= 90 and v['pitch_midi'] % 12 == chord['bass_pc']
               for v in voices for x in (clock.tick(v['start_seconds']),))


def _complete_texture(guitar, placed, fixed, slots, allowed, chords, positions, clock,
                      strums, bass_voice, ir, gate, pure, changes):
    from accompaniment_policy import active, locked
    targets = {e['target_tick'] for e in guitar.get('instrumental_techniques', ())}
    pos_ticks = [p['tick'] for p in positions]
    fixed_ids = {n['id'] for n in fixed}
    stops = [r['start_tick'] for key in ('rest_intervals', 'lead_opened_intervals')
             for r in gate.get(key, ())]
    stops.extend(gate.get('jump_ticks', ()))
    stops.extend(r['start_tick'] for r in pure)
    stops.extend(n['start_tick'] for n in fixed)
    pending = []
    # 先保留旧伴奏起音，新增音只占一个十六分。延音等全部拨弦落定后再计算。
    for t, (bar, beat, _, on_beat, strong) in sorted(slots.items()):
        interval, chord = containing(allowed, t), containing(chords, t)
        if (not interval or not chord or not chord.get('frets') or chord.get('bass_pc') is None
                or chord.get('sounding_name') in ('N.C.', 'N.C') or t in strums or t in targets):
            continue
        sid = interval['section_id']
        if not active(ir, pure, gate, sid, t):
            continue
        section = containing(ir['sections'], t)
        hard_end = min(bar['end_tick'], chord['end_tick'], section['end_tick'],
                       min((x for x in stops if x > t), default=clock.total_ticks))
        ceiling = min([hard_end, interval['end_tick']] + [r['start_tick'] for r in gate.get('ringout_intervals', ())
                                                          if r['start_tick'] > t])
        group = [n for n in placed if n['start_tick'] == t]
        if any(n['id'] in fixed_ids or locked(guitar, n) for n in group):
            continue
        existing = next((n for n in group if n['role'] == 'bass'), None)
        if existing:
            # 已通过旧版尾响判定的拨弦可以越过起音窗，仍受小节线、变调夹和后续拨弦约束。
            tail = containing(gate.get('ringout_intervals', ()), interval['end_tick'])
            if tail and tail['section_id'] == sid and existing['end_tick'] > interval['end_tick']:
                # 仅已验过的尾音可跨线。旧规划已核对连续和弦，跳转处必须重新拨弦。
                ceiling = min(existing['end_tick'], tail['end_tick'], section['end_tick'],
                              min((x for x in stops if x > t), default=clock.total_ticks))
            pending.append((existing, ceiling, bar))
            continue
        if not (strong or on_beat) or ceiling < t + 120:
            continue
        if any(n['role'] == 'bass' and n['start_tick'] < t < n['end_tick'] for n in placed):
            continue
        if not strong and (group or any(n['start_tick'] < t < n['end_tick'] for n in placed)):
            continue
        if any(n.get('role') == 'harmony' for n in group):
            continue
        # 保留已确认的尾音呼吸和可能的单起音技巧。
        if any(r['start_tick'] == interval['end_tick'] and r['end_tick']-r['start_tick'] >= beat
               and r['start_tick']-t <= beat for r in gate.get('ringout_intervals', ())):
            continue
        if group and any(n.get('role') == 'instrumental_melody' and n['end_tick'] == t
                         and n['string'] == group[0]['string'] for n in placed):
            continue
        if t == bar['start_tick'] and section['end_tick'] < bar['end_tick']:
            ceiling = reconcile_section_handover(bar, section, placed, ceiling)
            if not ceiling or ceiling < t + 120:
                continue
        cap = capo_at(guitar, t)
        frets = sorted(((int(s), f) for s, f in chord['frets'].items()
                        if 0 <= f <= min(12, guitar.get('configuration', {}).get('maximum_fret', 12))), reverse=True)
        root = next((s for s, f in frets if (TUNING[s]+cap+f) % 12 == chord['bass_pc']), None)
        if root is None:
            continue
        want_bass = strong or _bass_intent(bass_voice, sid, chord, t, clock)
        options = []
        for s, f in frets:
            pitch = TUNING[s]+cap+f
            bass = pitch % 12 == chord['bass_pc'] and s >= 4
            if not bass and any(m['start_tick'] <= t < m['end_tick'] and any(e.get('foreground') for e in m['events'])
                                for m in ir.get('motif_voices',())):
                continue
            handover = bar['start_tick'] == t and section['end_tick'] < bar['end_tick']
            if not bass and (s >= root or want_bass and group or handover):
                continue
            role = 'bass' if bass else 'harmony'
            if any(n['role'] == 'instrumental_melody' and n['start_tick'] <= t < n['end_tick']
                   and pitch >= n['pitch_midi']-(4 if n.get('foreground_id') else 0) for n in placed):
                continue
            end = _playable_release(t, min(t+240, ceiling), s, f, pitch, role, placed,
                                    guitar, positions, pos_ticks)
            if end >= t+120:
                options.append(dict(id=f'inst33_{t}', start_tick=t, end_tick=t+120 if bass else end,
                                    string=s, fret=f, pitch_midi=pitch, role=role, velocity=78 if bass else 56,
                                    section=section['kind'], chord_id=chord['chord_id'],
                                    source_attack_seconds=clock.seconds(t), source='instrumental_arrangement_v2',
                                    instrumental_arrangement_v2=True))
        if options:
            options.sort(key=lambda n: ((n['role']=='bass') != want_bass, abs(n['string']-root)))
            note = options[0]
            placed.append(note)
            change = changes.setdefault(bar['start_tick'], dict(end=bar['end_tick'], old={}, new={}))
            change['new'][note['id']] = (strong, options[1:])
            if note['role'] == 'bass':
                pending.append((note, ceiling, bar))
    for note, limit, bar in pending:
        t = note['start_tick']
        # 后续实际采用的低音、同弦拨弦或换把都可能提前结束延音。
        adjacent = [n for n in placed if n is not note and n['start_tick'] < limit and n['end_tick'] > t]
        limit = min([limit] + [n['start_tick'] for n in adjacent if n['role']=='bass' and n['start_tick']>t])
        end = _playable_release(t, limit, note['string'], note['fret'], note['pitch_midi'],
                                'bass', adjacent, guitar, positions, pos_ticks)
        if end > bar['end_tick']:
            note['verified_ringout'] = True
        if end >= t+120 and end != note['end_tick']:
            change = changes.setdefault(bar['start_tick'], dict(end=bar['end_tick'], old={}, new={}))
            change['old'][note['id']] = note['end_tick']
            note['end_tick'] = end


def solve_texture(guitar, vocal, generated, changes, solve):
    """发生冲突时只处理相关小节。每次都从头验算连续按弦。"""
    import re
    while True:
        try:
            solve(guitar, vocal, scopes=generated & {n['id'] for n in guitar['notes']})
            return
        except ValueError as exc:
            match = re.search(r'(\d+)$', str(exc))
            if not match or not changes:
                raise
            tick = int(match[1])
            start = next((a for a, row in changes.items() if a <= tick < row['end']), None)
            if start is None:
                raise
        change = changes[start]
        new, old = change['new'], change['old']
        notes = guitar['notes']
        local = sorted((n for n in notes if n['id'] in old or n['id'] in new),
                       key=lambda n: abs(n['start_tick']-tick))
        held = next((n for n in local if n['id'] in old and n['start_tick'] <= tick < n['end_tick']
                     and n['end_tick'] > old[n['id']]), None)
        if held:
            held['end_tick'] = old.pop(held['id'])
            continue
        other = next((n for n in local if n['id'] in new and new[n['id']][1]), None)
        if other:
            other.update(new[other['id']][1].pop(0))
            continue
        weak = [n for n in local if n['id'] in new and not new[n['id']][0]]
        if weak:
            notes.remove(min(weak, key=lambda n: n['velocity']))
            continue
        for n in local:
            if n['id'] in new:
                notes.remove(n)
            else:
                n['end_tick'] = old[n['id']]
        del changes[start]
