"""Freeze independent attacks and the picking grid before recovering any loop notes."""
from bisect import bisect_left, bisect_right, insort
from collections import Counter, defaultdict
from math import ceil, floor

from accompaniment_analysis import SongClock
from accompaniment_observations_v38 import US, project, sealed
from accompaniment_plan_v38 import (WEIGHTS, _cadence_heads, _rhythmic_support, _segments,
                                    _tail_attacks, _timeline, _voice_and_breaths, core,
                                    effective_sections)
import accompaniment_plan_v39 as acoustic
from accompaniment_policy import shared_plan_version_for
from guitar_rhythm_beams import beat_origin, beat_ticks
from harmony_v2_guitar import _digest

FINE_GRID = 60
GRID = 120
STYLE_US = 48_000
BACKING_FIELDS = ('attack_count', 'cluster_count', 'beat_span', 'non_pad_coverage', 'pad_share',
                  'guitar_weight', 'piano_weight', 'ge2_clusters', 'ge3_clusters', 'continuous_picking')
FAMILY_FIELDS = ('family', 'views', 'start_us', 'end_us', 'band_db', 'level_db',
                 'rise_db', 'contrast_db', 'sustain_db', 'source')
OBSERVATION_FIELDS = ('version', 'views', 'view_coverage', 'quiet_us', 'events', 'source_bindings',
                      'input_binding_digest', 'coverage', 'cache_key', 'cache_sha256')
EVENT_FIELDS = ('id', 'pitch', 'candidates', *FAMILY_FIELDS)


def require_observations(record):
    missing = [key for key in OBSERVATION_FIELDS if key not in record]
    if missing:
        raise ValueError('协议 7 原始观测缺少字段 ' + ', '.join(missing))
    for row in record['events']:
        missing = [key for key in EVENT_FIELDS if key not in row]
        if missing:
            raise ValueError(f"协议 7 观测 {row.get('id')} 缺少字段 " + ', '.join(missing))


def onset_clusters(rows, width=acoustic.ATTACK_US):
    """Use the first onset as the anchor and bound the span across all pitches."""
    cluster = []
    for row in sorted(rows, key=lambda r: (r['start_us'], r['pitch'], r['id'])):
        if cluster and row['start_us'] - cluster[0]['start_us'] > width:
            yield cluster
            cluster = []
        cluster.append(row)
    if cluster:
        yield cluster


def pinch_width(bar, clock, grid):
    if grid == GRID:
        return acoustic.ATTACK_US
    a,z = bar['start_tick'],bar['end_tick']
    slot_us = (clock.seconds(z)-clock.seconds(a))*US*grid/(z-a)
    return min(acoustic.ATTACK_US,round(.45*slot_us))


def bar_index(bars, starts, tick):
    i = bisect_right(starts, max(0, tick)) - 1
    return i if i >= 0 and tick < bars[i]['end_tick'] else None


def grid_slot(bar, tick, grid):
    start, end = bar['start_tick'], bar['end_tick']
    return start + min((end-start-1)//grid, max(0, round((tick-start)/grid))) * grid


def onset_slot(gate, clock, us, proposed, *, grid=GRID, lead=False, bounds=None, barriers=(), cuts=()):
    ringout = [(r['start_tick'], r['end_tick']) for r in gate['timeline_v38'] if r['state']=='ringout']
    return acoustic.onset_slot(gate,clock,us,proposed,grid=grid,lead=lead,bounds=bounds,
                               barriers=(*barriers,*ringout),cuts=cuts)


def limit_at_start_v310(windows, attacks, clock):
    starts = defaultdict(list)
    for r in attacks:
        raw = clock.tick(r['start_us']/US)
        starts[max(0, round(raw/FINE_GRID)*FINE_GRID)].append(max(0, floor(raw)))
    for before, after in zip(windows, windows[1:]):
        tick = after['start_tick']
        if after['state']=='active' and tick in starts:
            after['start_tick'] = before['end_tick'] = max(before['start_tick'], min(tick,*starts[tick]))
    return [r for r in windows if r['start_tick'] < r['end_tick']]


def resolve_pass1(record, clock, peaks, bars, terminal_us):
    resolved, superseded = acoustic.resolve(record,clock,peaks,bars,terminal_us,use_repeats=False)
    plan = dict(version=shared_plan_version_for(7),resolved_events=resolved,superseded_events=superseded)
    quiet = record.get('quiet_us', ())
    rows = [r for r in acoustic.event_rows(dict(observations=record,plan=plan),clock)
            if acoustic.within_recording(r['start_us'],quiet,terminal_us)]
    attacks = list(acoustic._attacks(rows,peaks))
    accepted = {r['id'] for r in attacks if r['family']=='guitar'}
    alternatives = [r for row in rows if row['family']!='guitar'
                    if (r := acoustic.original_candidate(row,'guitar',clock)) is not None
                    and acoustic.within_recording(r['start_us'],quiet,terminal_us)]
    # The resolver already independently confirmed these alternate labels. Check
    # their family-specific attack again on the deduplicated timeline.
    guitar = [r for r in rows if r['id'] in accepted]
    guitar = list(acoustic._attacks(sorted(guitar+alternatives,
                  key=lambda r:(r['start_us'],r['pitch'],r['id'])),peaks))
    return rows, attacks, guitar, resolved, superseded


def accepted_guitar(snapshot, clock, *, include_repeats=True):
    plan = snapshot['plan']
    accepted = set(plan['guitar_attacks'])
    if include_repeats:
        accepted.update(plan['repeated_support'])
    for row in acoustic.event_rows(snapshot,clock):
        if row['id'] in accepted:
            r = acoustic.original_candidate(row,'guitar',clock)
            if r is not None:
                yield r


def _backing(bar, a, z, windows, attacks, guitar, clock):
    primary = {r['id']:r for r in attacks}
    guitar = [r for r in guitar if (winner:=primary.get(r['id'])) is None
              or winner['family'] in ('guitar', *acoustic.BACKGROUND)]
    primary.update((r['id'],r) for r in guitar)
    weights = Counter()
    for item in core(primary.values(),precise=True)['core']:
        weights[item['family']] += item['weight']
    total = sum(weights.values())
    pad = sum(weights[f] for f in acoustic.BACKGROUND)
    denominator = total-pad
    weight, piano = weights['guitar'], weights['piano']
    coverage = round(weight/denominator,6) if denominator else None
    sizes = [len({r['pitch'] for r in cluster}) for cluster in onset_clusters(guitar,STYLE_US)]
    unit = beat_ticks(bar.get('meter', (4,4)))
    origin = beat_origin(bar['start_tick'],bar['end_tick'],unit,bar.get('pickup'))
    active = [(r['start_tick'],r['end_tick']) for r in windows if r['state']=='active'
              and a<r['end_tick'] and r['start_tick']<z]
    beats = {k for k in range((a-origin)//unit, (z-1-origin)//unit+1)
             if any(max(a,x,origin+k*unit)<min(z,y,origin+(k+1)*unit) for x,y in active)}
    hit = {(max(0,clock.tick(r['start_us']/US))-origin)//unit for r in guitar}
    span = round(len(beats & hit)/len(beats),6) if beats else 0
    return dict(attack_count=len(guitar),cluster_count=len(sizes),beat_span=span,
                non_pad_coverage=coverage,pad_share=round(pad/total,6) if total else 0,
                guitar_weight=weight,piano_weight=piano,ge2_clusters=sum(n>=2 for n in sizes),
                ge3_clusters=sum(n>=3 for n in sizes),
                continuous_picking=coverage is not None and coverage>=.55 and len(sizes)>=4
                and span>=.5 and weight>piano)


def picking_grid(bar, guitar, clock):
    onsets = [cluster[0]['start_us'] for cluster in onset_clusters(guitar,pinch_width(bar,clock,FINE_GRID))]
    relative = [clock.tick(us/US)-bar['start_tick'] for us in onsets]
    fine = [round(t/FINE_GRID)*FINE_GRID for t in relative]
    coarse = [round(t/GRID)*GRID for t in relative]
    close = [abs(t-slot)<=18+1e-8 for t,slot in zip(relative,fine)]
    pairs = 0
    used = -1
    for i,(a,z) in enumerate(zip(onsets,onsets[1:])):
        j = i+1
        if (i>used and z-a>=75_000 and coarse[i]==coarse[j] and fine[i]!=fine[j]
                and close[i] and close[j]):
            pairs += 1
            used = j
    if pairs>=2:
        return FINE_GRID
    a,z = bar['start_tick'],bar['end_tick']
    quarter = (clock.seconds(z)-clock.seconds(a))*480/(z-a)
    if quarter>=.85-1e-9:
        pulses = sum(slot%GRID==FINE_GRID and close[i] and abs(relative[i]-coarse[i])>=35-1e-8
                     and (i==0 or onsets[i]-onsets[i-1]>=55_000)
                     and (i+1==len(onsets) or onsets[i+1]-onsets[i]>=55_000)
                     for i,slot in enumerate(fine))
        if pulses>=2:
            return FINE_GRID
    return GRID


def _harmony(shared):
    rows = sorted(shared.get('harmony_windows', ()),key=lambda r:r['start_tick'])
    fallback = sorted(shared.get('harmony', ()),key=lambda r:r['start_tick'])
    indexes = [([r['start_tick'] for r in group],group) for group in (rows,fallback)]

    def pitches(t):
        for starts,group in indexes:
            i = bisect_right(starts,t)-1
            if i>=0 and t<group[i]['end_tick']:
                chord = group[i].get('selected') if group is rows else group[i]
                if chord and chord.get('name') not in ('N.C.','N.C','NC') and chord.get('pitch_classes'):
                    return chord['pitch_classes']
        return ()

    return pitches


def _strong_strum(guitar, harmony, clock):
    from default_guitar_song_plan_v24 import RULES

    clusters = list(onset_clusters(guitar,STYLE_US))
    hits = []
    pairs = 0
    for cluster in clusters:
        pitches = {r['pitch'] for r in cluster}
        pairs += len(pitches)>=2
        if len(pitches)>=3:
            tick = clock.tick(cluster[0]['start_us']/US)
            chord = harmony(tick)
            if sum(p%12 in chord for p in pitches)/len(pitches)>=RULES['match']:
                hits.append(tick)
    return (len(hits)>=2 and len(hits)/len(clusters)>=RULES['triples'] and pairs/len(clusters)>=RULES['pairs']
            and any(abs((b-a)/GRID-round((b-a)/GRID))*GRID<=32 for a,b in zip(hits,hits[1:])))


def _picking_phrases(bars, routes, local, windows, shared, clock, capo_edges):
    from default_guitar_song_plan import _features
    from default_guitar_song_plan_v21 import RULES

    harmony = _harmony(shared)
    closed = [(r['start_tick'],r['end_tick']) for r in windows if r['state']!='active']
    phrases = []
    for i,(b,route,guitar) in enumerate(zip(bars,routes,local)):
        route['picking_grid'] = GRID
        features = _features([dict(b,full=not b.get('pickup'),measure=b['number'])],shared,clock.project)
        drums = (features.get('drum_ratio',0)>=RULES['strong_drum_ratio']
                 and features.get('drum_rms',0)>=RULES['strong_drum_rms'])
        route['strong_drums'] = drums
        backing = route['guitar_backing']
        lead_guitar = route['leader']=='guitar' and (
            route['style']=='picking' or (route['routes']['guitar']['coverage'] or 0)>=.48
            and backing['cluster_count']>=4)
        if not guitar or drums or not (lead_guitar or backing['continuous_picking']) or _strong_strum(guitar,harmony,clock):
            continue
        route['picking_grid'] = picking_grid(b,guitar,clock)
        left = local[i-1] if i else ()
        last = guitar[-1]['start_tick']
        joins = (phrases and phrases[-1][-1]==i-1 and bars[i-1]['end_tick']==b['start_tick']
                 and bars[i-1].get('meter')==b.get('meter')
                 and not any(bars[i-1]['start_tick']<t<b['end_tick'] for t in capo_edges)
                 and not any(a<last and left[0]['start_tick']<z for a,z in closed))
        if not joins:
            phrases.append([])
        phrases[-1].append(i)
    for phrase in phrases:
        grids = [routes[i]['picking_grid'] for i in phrase]
        for j,i in enumerate(phrase[1:-1],1):
            if grids[j-1]==grids[j+1]==FINE_GRID:
                routes[i]['picking_grid'] = FINE_GRID
    return phrases


def _same_slot(clock, bar, here, other_bar, there):
    slot,raw,grid = here
    other_slot,other_raw,other_grid = there
    if slot!=other_slot and (grid==other_grid or round(raw/FINE_GRID)!=round(other_raw/FINE_GRID)):
        return False
    a,b = bar['start_tick'],other_bar['start_tick']
    return (abs(clock.seconds(a+raw)-clock.seconds(a+other_raw))<=.042000001
            and abs(clock.seconds(b+raw)-clock.seconds(b+other_raw))<=.042000001)


def _shared_anchors(clock, bar, here, other_bar, there):
    matches = []
    for (x,p),slot in here.items():
        for (y,q),other in there.items():
            if p!=q or not _same_slot(clock,bar,slot,other_bar,other):
                continue
            if any((a,b)!=(x,p) and (c,d)!=(y,q) for a,b,c,d in matches):
                return True
            matches.append((x,p,y,q))
    return False


def repeated_support(record, rows, local, bars, routes, phrases, windows, vocal, shared, peaks, terminal_us):
    """Recover only an observed local guitar attack and only from frozen neighbors."""
    clock = SongClock(vocal)
    quiet = record.get('quiet_us', ())
    starts = [b['start_tick'] for b in bars]
    nearby = acoustic._nearby(peaks)
    observed = {r['id']:r for r in project(record,clock)}
    coupled = acoustic._coupled_octaves(observed.values())
    decisions = {r['id']:r['kind'] for r in vocal['vocal_cleanup_v38']['record']['decisions']}
    sung = [(n['start_tick'],n['end_tick'],n['pitch_midi']) for n in vocal['quantized_notes']
            if decisions[n['id']] in ('lyric_vocal','wordless_vocal') and n['pitch_midi'] is not None]
    harmony = _harmony(shared)
    groups = {i:phrase for phrase in phrases for i in phrase}
    primary = [r for guitar in local for r in guitar]
    accepted = {r['id'] for r in primary}
    pitch_onsets = defaultdict(list)
    for r in sorted(primary,key=lambda r:r['start_us']):
        pitch_onsets[r['pitch']].append(r['start_us'])
    patterns = []
    loop_bars = defaultdict(list)
    for i,(bar,route,guitar) in enumerate(zip(bars,routes,local)):
        a,z = bar['start_tick'],bar['end_tick']
        patterns.append({})
        grid = route['picking_grid']
        for cluster in onset_clusters(guitar,pinch_width(bar,clock,grid)):
            raw = clock.tick(cluster[0]['start_us']/US)
            slot = grid_slot(bar,raw,grid)-a
            for r in cluster:
                patterns[-1].setdefault((slot,r['pitch']),(slot,raw-a,grid))
        loop_bars[tuple(bar.get('meter', (4,4))),z-a].append(i)

    peers = {}
    for indices in loop_bars.values():
        for i in indices:
            peers[i] = [j for j in indices if i!=j and len(patterns[i])>=2 and len(patterns[j])>=2
                        and _shared_anchors(clock,bars[i],patterns[i],bars[j],patterns[j])]
    for row in rows:
        original = observed.get(row['id'])
        if original is None or row['id'] in accepted or original['end_us']-original['start_us']<45_000:
            continue
        r = acoustic.original_candidate(row,'guitar',clock)
        if r is None:
            r = next((n for n in acoustic._family_rows([original]) if n['family']=='guitar'),None)
        if r is None or r['end_us']-r['start_us']<45_000 or r['contrast_db']<3 or r['band_db']<=-86:
            continue
        if r['band_db']<r['level_db']-30 or coupled(r):
            continue
        us = r['start_us']
        raw = clock.tick(us/US)
        i = bar_index(bars,starts,raw)
        if (i is None or i!=bar_index(bars,starts,clock.tick(original['start_us']/US))
                or not acoustic.within_recording(us,quiet,terminal_us)):
            continue
        window = acoustic._inside(windows,max(0,raw))
        if not window or window['state']!='active':
            continue
        flux = nearby(us,STYLE_US)
        if not (r['rise_db']>=1.5 or len(set(r['views']))>=2 and r['contrast_db']>=4
                or any(p['drum_ratio']<1.5 and p['prominence']>=.8 for p in flux)):
            continue
        pitch = r['pitch']
        same_pitch = pitch_onsets[pitch]
        k = bisect_left(same_pitch,us-acoustic.ATTACK_US)
        if k<len(same_pitch) and same_pitch[k]<=us+acoustic.ATTACK_US:
            continue
        if (any(a<=raw<z and abs(pitch-p) in (0,12) for a,z,p in sung) and r['rise_db']<4
                and not any(p['drum_ratio']<.65 and p['prominence']>=1.2 for p in flux)):
            continue
        bar = bars[i]
        rel = raw-starts[i]
        grid = routes[i]['picking_grid']
        slot = (grid_slot(bar,raw,grid)-starts[i],rel,grid)
        exact = any(p==pitch and _same_slot(clock,bar,slot,bars[j],other)
                    for j in peers[i] for (_,p),other in patterns[j].items())
        if not exact:
            local_clusters = list(onset_clusters(local[i],pinch_width(bar,clock,grid)))
            k = bisect_left([c[0]['start_us'] for c in local_clusters],us)
            anchor = pitch%12 in harmony(raw) or any(n['pitch']==pitch
                for cluster in local_clusters[max(0,k-1):k+1] for n in cluster
                if abs(clock.tick(n['start_us']/US)-raw)<=beat_ticks(bar.get('meter',(4,4))))
            if not anchor:
                continue
            votes = sum(any(_same_slot(clock,bar,slot,bars[j],other) for other in set(patterns[j].values()))
                        for j in groups.get(i, ()) if j!=i and bars[j].get('meter')==bar.get('meter'))
            if votes<3:
                continue
        insort(same_pitch,us)
        yield r


def build(vocal, shared, record, full, *, recover_harmonic=True):
    clock = SongClock(vocal)
    bars = vocal['timing']['measure_timeline']
    starts = [b['start_tick'] for b in bars]
    peaks = full['peaks']
    decay = shared.get('terminal_decay_constraint',{}).get('observation') or {}
    terminal_seconds = decay['start_seconds'] if decay.get('status')=='supported' else clock.seconds(clock.total_ticks)
    terminal = min(clock.total_ticks,max(0,ceil(clock.tick(terminal_seconds)-1e-6)))
    terminal_us = round(terminal_seconds*US)
    quiet = record.get('quiet_us', ())
    rows,attacks,guitar,resolved,superseded = resolve_pass1(record,clock,peaks,bars,terminal_us)
    attack_ids = {n['id'] for n in attacks}
    primary = attacks+[r for r in guitar if r['id'] not in attack_ids]
    tail = list(_tail_attacks(shared,clock,attacks))
    rhythm = list(_rhythmic_support(shared,clock,attacks,peaks))
    cadence = list(_cadence_heads(shared,clock,attacks,peaks))
    timeline_attacks = [r for r in primary+tail+rhythm+cadence
                        if acoustic.within_recording(r['start_us'],quiet,terminal_us)]
    windows = limit_at_start_v310(_timeline(clock,timeline_attacks,peaks,quiet,precise=True,grid=FINE_GRID),
                                  primary,clock)
    activity = acoustic.harmonic_activity(windows,shared,clock,primary,peaks,quiet,terminal) if recover_harmonic else []
    windows = acoustic.apply_harmonic_activity(windows,activity)
    if terminal<clock.total_ticks:
        windows = [dict(r,end_tick=min(terminal,r['end_tick'])) for r in windows if r['start_tick']<terminal]
        windows.append(dict(start_tick=terminal,end_tick=clock.total_ticks,state='ringout'))
    # Restrict both guitar backing votes and loop anchors to measured active time.
    local = [[] for _ in bars]
    guitar = [r for r in guitar if (w:=acoustic._inside(windows,max(0,clock.tick(r['start_us']/US))))
              and w['state']=='active']
    for r in guitar:
        i = bar_index(bars,starts,clock.tick(r['start_us']/US))
        if i is not None:
            local[i].append(r)
    voice,breaths = _voice_and_breaths(vocal,clock)
    structure = shared.get('sections',[])
    effective = effective_sections(structure,voice,clock,windows,precise=True)
    times = [r['start_tick'] for r in attacks]
    guitar_ticks = [max(0,clock.tick(r['start_us']/US)) for r in guitar]

    def segment(bar,a,z):
        group = attacks[bisect_left(times,a):bisect_left(times,z)]
        activity = sorted({n['kind'] for n in voice if n['start_tick']<z and a<n['end_tick']})
        sizes = [len({r['pitch'] for r in c}) for c in onset_clusters(
                 (r for r in group if r['family']=='guitar'),STYLE_US)]
        style = 'strum' if sizes and sum(n>=2 for n in sizes)/len(sizes)>=.55 else 'picking' if sizes else 'other'
        result = dict(start_tick=a,end_tick=z,vocal=activity,style=style,**core(group,precise=True))
        if bar is not None:
            picking = guitar[bisect_left(guitar_ticks,a):bisect_left(guitar_ticks,z)]
            result['guitar_backing'] = _backing(bar,a,z,windows,group,picking,clock)
        return result

    routes,halves,phrases = _segments(bars,segment)
    picking_phrases = _picking_phrases(bars,routes,local,windows,shared,clock,shared.get('capo_edges', ()))
    repeats = list(repeated_support(record,rows,local,bars,routes,picking_phrases,windows,
                                    vocal,shared,peaks,terminal_us))
    updates = {r['id']:r for r in resolved}
    sources = {r['id']:r for r in rows}
    for r in repeats:
        if sources[r['id']]['family']!='guitar':
            current = updates.setdefault(r['id'],dict(id=r['id']))
            alternate = [n for n in current.get('family_attacks', ()) if n['family']!='guitar']
            current['family_attacks'] = alternate+[{key:r[key] for key in FAMILY_FIELDS}]
    extra = dict(harmonic_activity=activity) if activity else {}
    return sealed(version=shared_plan_version_for(7),weights=WEIGHTS,clock_digest=_digest(vocal['timing']),
                  effective_sections=effective,tail_attacks=tail,rhythm_attacks=rhythm,cadence_heads=cadence,
                  terminal_start_tick=terminal,terminal_start_us=terminal_us,voice=voice,breaths=breaths,
                  structure=structure,gate=windows,attacks=[r['id'] for r in attacks],
                  guitar_attacks=sorted(r['id'] for r in guitar),repeated_support=sorted(r['id'] for r in repeats),
                  resolved_events=sorted(updates.values(),key=lambda r:r['id']),superseded_events=superseded,
                  bars=routes,halves=halves,phrases=phrases,**extra)
