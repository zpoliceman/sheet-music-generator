"""Resolve four-view-1 instrument labels and preserve the measured onset across soft gates."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from math import floor
from statistics import median

from accompaniment_observations_v38 import US, project
from polyphonic_ir_v3 import NON_PITCHED_FAMILIES

GRID = 120
ATTACK_US = 42_000
TARGETS = ('guitar', 'piano')
BACKGROUND = ('strings_ensemble', 'synth_pad', 'organ')


def _inside(rows, tick):
    return next((r for r in rows if r['start_tick'] <= tick < r['end_tick']), None)


def _nearby(peaks):
    peaks = sorted(peaks, key=lambda r: r['time_us'])
    times = [p['time_us'] for p in peaks]

    def at(us, width=55_000):
        return peaks[bisect_left(times, us-width):bisect_right(times, us+width)]

    return at


def strong_attack(row):
    return (row['family'] not in NON_PITCHED_FAMILIES and len(set(row['views'])) >= 2
            and row['rise_db'] >= 2.5 and row['contrast_db'] >= 4.5 and row['band_db'] > -85)


def acoustic_groups(rows):
    """Group the attacks of each pitch in source microseconds, before score quantization."""
    pitches = defaultdict(list)
    for row in rows:
        pitches[row['pitch']].append(row)
    for pitch in sorted(pitches):
        group = []
        for row in sorted(pitches[pitch], key=lambda n: (n['start_us'], n['id'])):
            if group and row['start_us']-group[0]['start_us']>ATTACK_US:
                yield group
                group = []
            group.append(row)
        if group:
            yield group


def _coupled_octaves(rows):
    tones = defaultdict(list)
    for r in rows:
        if r['family'] not in NON_PITCHED_FAMILIES and r['contrast_db']>=3 and r['end_us']-r['start_us']>=45_000:
            tones[r['pitch']].append(r)
    for pitch in tones:
        tones[pitch].sort(key=lambda r:r['start_us'])
    times = {pitch:[r['start_us'] for r in group] for pitch,group in tones.items()}

    def coupled(r):
        pitch,us = r['pitch']-12,r['start_us']
        starts = times.get(pitch,())
        a,z = bisect_left(starts,us-18_000),bisect_right(starts,us+18_000)
        return any(n['band_db']-r['band_db']>=7 and r['rise_db']<max(5,n['rise_db']+3)
                   for n in tones.get(pitch,())[a:z])

    return coupled


def _attacks(events, peaks, repeated=()):
    events = list(events)
    nearby = _nearby(peaks)
    coupled_octave = _coupled_octaves(events)
    previous = {}
    for r in events:
        if r['family'] in NON_PITCHED_FAMILIES or r['end_us']-r['start_us'] < 45_000:
            continue
        local = nearby(r['start_us'])
        flux = any(p['drum_ratio'] < 2 and p['prominence'] >= .7 for p in local)
        pitched_flux = any(p['drum_ratio'] < .65 and p['prominence'] >= 1
                           and p.get('reexcitation', 0) >= .7 for p in local)
        views = len(set(r['views']))
        multi = views >= 2
        key = (r['family'], r['pitch'])
        repeat = (r['id'],r['family']) in repeated
        held = previous.get(key)
        if (not multi and r['family'] in TARGETS and held and r['rise_db']<1
                and r['start_us']<=held['end_us']+ATTACK_US and not repeat):
            continue
        corroborated = multi or flux
        contrast = 2. if multi and flux else 2.6 if corroborated else 3.1
        # The relaxed floor applies only to an independently supported high note.
        weak = (r['family'] in TARGETS and r['pitch'] >= 60 and r['band_db'] > -80
                and r['contrast_db'] >= 4.5 and (views >= 3 or multi and pitched_flux)
                and (r['rise_db'] >= 2 or repeat) and not coupled_octave(r))
        margin = 29 if weak else 24 if multi else 21
        if (r['contrast_db'] >= contrast and r['band_db'] >= r['level_db']-margin
                and r['band_db'] > -93 and (corroborated or r['rise_db'] >= 8)):
            previous[key] = r
            yield dict(r, verified=multi or r['rise_db'] >= 8, flux=flux)


def repeated_support(rows, attacks, bars):
    rows = list(rows)
    starts = [b['start_tick'] for b in bars]
    coupled_octave = _coupled_octaves(rows)

    def locate(r):
        raw = r['start_tick']
        i = bisect_right(starts, raw)-1
        if i >= 0 and raw < bars[i]['end_tick']:
            slot = round((raw-starts[i])/GRID)*GRID
            if slot < bars[i]['end_tick']-starts[i]:
                return i, (slot, r['pitch'])

    patterns = defaultdict(lambda: defaultdict(set))
    verified = {(r['id'], r['family']) for r in attacks}
    for r in attacks:
        if r.get('verified') is True and r['family'] in TARGETS and (found := locate(r)):
            i, key = found
            patterns[r['family']][i].add(key)
    for r in rows:
        family = r['family']
        local_attack = (r['rise_db'] >= 2 or r['rise_db'] >= .15 and len(set(r['views'])) >= 3
                        and r['contrast_db'] >= 5 and r['band_db'] > -80)
        if (family not in TARGETS or (r['id'], family) in verified or not local_attack
                or r['contrast_db'] < 3.5 or r['band_db'] <= -85 or r['band_db'] < r['level_db']-28
                or r['band_db'] < r['level_db']-24 and coupled_octave(r)
                or r['end_us']-r['start_us'] < 45_000 or not (found := locate(r))):
            continue
        i, key = found
        same_family = patterns[family]
        here = same_family.get(i, set())
        if len(here) >= 2 and any(j != i and key in pat and len(pat & here) >= 2
                                  and bars[i].get('meter') == bars[j].get('meter')
                                  for j, pat in same_family.items()):
            yield r


def _family_rows(group, *, own_reference=False):
    by_family = defaultdict(dict)
    for r in group:
        candidates = r.get('candidates') or [(v, r['start_us'], r['end_us'], r['family'], 0)
                                               for v in r['views']]
        for view, start, end, family, _ in candidates:
            if family in NON_PITCHED_FAMILIES:
                continue
            item = (start, end, r['id'])
            prior = by_family[family].get(view)
            if prior is None or item < prior:
                by_family[family][view] = item
    for family, views in sorted(by_family.items()):
        times = sorted(views.values())
        start, _, ident = times[(len(times)-1)//2]
        if own_reference:
            r = next(n for n in group if n['id'] == ident)
        else:
            r = min(group, key=lambda n: (abs(n['start_us']-start), n['family'] != family,
                                          n['id'] != ident, n['id']))
        # Preserve the measured start of a clean cluster and keep each family's own release.
        if len(group) == 1 and family == r['family']:
            start = r['start_us']
        end = max(value[1] for value in times)
        span = max(b-a for a,b,_ in times)
        if span<45_000:
            end = min(end,start+span)
        yield dict(r,family=family,views=sorted(views),start_us=start,end_us=end)


def resolve(record, clock, peaks, bars, terminal_us, *, use_repeats=True, select_attacks=_attacks,
            own_family_refs=False):
    """Use one acoustic onset per pitch. Retain the distinct view votes for each label."""
    rows = (r for r in project(record, clock) if r['family'] not in NON_PITCHED_FAMILIES)
    quiet = record.get('quiet_us', ())
    groups = []
    candidates = []
    for group in acoustic_groups(rows):
        families = list(_family_rows(group, own_reference=own_family_refs))
        for r in families:
            _project_times(r, clock)
        if families:
            groups.append((group, families))
        candidates.extend(r for r in families if within_recording(r['start_us'],quiet,terminal_us))
    candidates.sort(key=lambda r:(r['start_us'],r['pitch'],r['family'],r['id']))
    anchors = list(select_attacks(candidates,peaks))
    repeats = {(r['id'],r['family']) for r in repeated_support(candidates,anchors,bars)} if use_repeats else set()
    attacks = _attacks(candidates,peaks,repeats) if use_repeats else anchors
    admissible = repeats | {(r['id'],r['family']) for r in attacks}
    nearby = _nearby(peaks)

    def confirmed(row):
        key = (row['id'],row['family'])
        if key not in admissible:
            return False
        if len(row['views']) >= 2 or key in repeats:
            return True
        return (row['rise_db'] >= 4 and row['contrast_db'] >= 4 and row['band_db'] > -85
                and any(p['drum_ratio'] < .65 and p['prominence'] >= 1.2
                        and p.get('reexcitation', 0) >= .7 for p in nearby(row['start_us'], ATTACK_US)))

    resolved = []
    suppressed = []
    for group, families in groups:
        original = max(group, key=lambda r: (len(set(r['views'])), r['rise_db'], -r['id']))
        def rank(r):
            return (len(r['views']), r['family']==original['family'], r['rise_db'],
                    r['contrast_db'], -r['id'], r['family'])
        usable = [r for r in families if r['end_us']-r['start_us']>=45_000
                  and within_recording(r['start_us'],quiet,terminal_us)]
        winner = max(usable or families,key=rank)
        targets = [r for r in usable if r['family'] in TARGETS and confirmed(r)]
        if targets and winner['family'] in (*TARGETS,*BACKGROUND):
            winner = max(targets,key=rank)
        votes = {r['family']:r['views'] for r in families}
        if (len(group)==1 and len(families)==1 and winner['views']==sorted(original['views'])
                and winner['end_us']==original['end_us']):
            continue
        keys = ('family','views','start_us','end_us','band_db','level_db','rise_db','contrast_db','sustain_db','source')
        fields = {k:winner[k] for k in keys if k in winner}
        retained = {winner['id']}
        alternate = []
        if winner['family'] in TARGETS:
            for row in targets:
                if row is winner:
                    continue
                proof = {k:row[k] for k in keys if k in row}
                if own_family_refs and row['id'] != winner['id']:
                    # A surviving attack must keep the raw observation that supplied
                    # it, even when the primary label came from another observation.
                    resolved.append(dict(id=row['id'], alternate_of=winner['id'], **proof))
                    retained.add(row['id'])
                else:
                    alternate.append(proof)
        resolved.append(dict(id=winner['id'],**fields,family_views=votes,family_attacks=alternate))
        suppressed.extend(r['id'] for r in group if r['id'] not in retained)
    return sorted(resolved, key=lambda r:r['id']), sorted(suppressed)


def _project_times(row, clock):
    row.update(start_tick=round(clock.tick(row['start_us']/US)),
               end_tick=round(clock.tick(row['end_us']/US)))


def event_rows(snapshot, clock):
    plan = snapshot['plan']
    rows = project(snapshot['observations'], clock)
    if plan.get('version') not in (3, 4, 5, 6):
        return rows
    updates = {r['id']:r for r in plan['resolved_events']}
    suppressed = set(plan['superseded_events'])
    output = []
    for r in rows:
        if r['id'] in suppressed:
            continue
        if r['id'] in updates:
            r.update(updates[r['id']])
            _project_times(r, clock)
        output.append(r)
    return sorted(output, key=lambda r: (r['start_tick'], r['start_us'], r['pitch'], r['id']))


def original_candidate(row, family, clock=None):
    if row['family']==family:
        return row
    for candidate in row.get('family_attacks', ()):
        if candidate['family']==family:
            result = dict(row,**candidate)
            if clock is not None:
                _project_times(result,clock)
            return result


def within_recording(us, quiet, terminal_us):
    return (terminal_us is None or us < terminal_us) and all(not a <= us < z for a, z in quiet)


def limit_at_start(windows, attacks, clock):
    """A forward grid snap must leave the accepted attack inside the measured active run."""
    starts = defaultdict(list)
    for r in attacks:
        tick = clock.tick(r['start_us']/US)
        starts[max(0, round(tick/GRID)*GRID)].append(max(0, floor(tick)))
    for before, after in zip(windows, windows[1:]):
        t = after['start_tick']
        if after['state'] == 'active' and t in starts:
            after['start_tick'] = before['end_tick'] = max(before['start_tick'], min(t, *starts[t]))
    return [r for r in windows if r['start_tick'] < r['end_tick']]


def has_local_harmony(window):
    """Use the current beat's pitch classes, before any adjacent-window smoothing."""
    from accompaniment_policy import ordered_total

    selected = window.get('selected') or {}
    if not selected.get('name') or selected['name'] in ('N.C.', 'N.C', 'NC'):
        return False
    pcs = sorted(set(selected.get('pitch_classes', ())))
    band = window.get('harmonic_mid_chroma', window.get('chroma', ()))
    if len(band)!=12 or len(pcs)<2 or any(type(p) is not int or not 0<=p<12 for p in pcs):
        return False
    total = ordered_total(band)
    if total<=0:
        return False
    tones = sorted((band[p] for p in pcs),reverse=True)
    return (ordered_total(sorted(band,reverse=True)[:3])>=.47*total
            and ordered_total(tones)>=(len(pcs)/12+.12)*total
            and tones[1]>=.045*total)


def _continuous_decay(energy):
    """A steady drop can span several short measures."""
    start = None
    drops = []

    def decreasing():
        return len(drops)>=4 or (len(drops)==3 and max(drops)<=2*min(drops))

    for before,after in zip(energy,energy[1:]):
        drop = before['harmonic_rms']-after['harmonic_rms']
        if before['end_tick']==after['start_tick'] and drop>0:
            if start is None:
                start = before['start_tick']
            drops.append(drop)
        else:
            if decreasing():
                yield start,before['end_tick']
            start,drops = None,[]
    if decreasing():
        yield start,energy[-1]['end_tick']


def _empty_section(row):
    return 'analyzed_empty' in (row.get('section_status'),row.get('status'),row.get('kind'))


def harmonic_activity(windows, shared, clock, attacks, peaks, quiet_us, terminal):
    """Rescue gaps in pitch tracking from sustained harmonic energy and repeated peaks."""
    from instrumental_arrangement_v2 import _merge
    from strum_transcription_solver import _cadence_energy

    energy = sorted(shared.get('harmony_windows',()),key=lambda row:row['start_tick'])
    levels = [r['harmonic_rms'] for r in energy if r.get('harmonic_rms',0)>0
              and not r.get('below_harmonic_analysis_energy_floor')]
    anchors = sorted(r['start_tick'] for r in attacks)
    gaps = [(a,z) for a,z in _merge((r['start_tick'],r['end_tick']) for r in windows
             if r['state'] in ('ambient_rest','ringout')) if z-a>=3*480]
    if not levels or len(anchors)<2 or not gaps:
        return []

    floor_rms = max(.02,.9*median(levels))
    quiet = [(clock.tick(a/US),clock.tick(z/US)) for a,z in quiet_us]
    # Once the body drops below the activity floor it is already closed. Its
    # subsequent fade must not reach backwards into the last loud beats.
    decays = list(_continuous_decay([r for r in energy if r.get('harmonic_rms',0)>=floor_rms]))
    empty = [(r['start_tick'],r['end_tick']) for r in shared.get('sections',()) if _empty_section(r)]
    empty.extend((r['start_tick'],r['end_tick']) for r in shared.get('measure_textures',())
                 if _empty_section(r) or (r.get('section') in ('intro','interlude','outro')
                                          and r.get('kind')=='silence'))
    starts = [r['start_tick'] for r in energy]
    for b in clock.project['timing']['measure_timeline']:
        a,z = b['start_tick'],b['end_tick']
        body = [r.get('harmonic_rms',0) for r in energy[bisect_left(starts,a):bisect_left(starts,z)]]
        if (len(body)>=3 and all(y<x for x,y in zip(body,body[1:]))) or _cadence_energy(b,shared):
            decays.append((a,z))
    blocked = [*decays,*empty]
    pulses = sorted(clock.tick(p['time_us']/US) for p in peaks
                    if p['prominence']>=1.25 and p['strength']>=1.8 and p['drum_ratio']<=2
                    and p['reexcitation']>=1.03)

    runs = []
    for r in energy:
        a,z = r['start_tick'],r['end_tick']
        if (r.get('harmonic_rms',0)<floor_rms or r.get('below_harmonic_analysis_energy_floor')
                or r.get('drum_ratio',1)>.72 or any(x<z and a<y for x,y in quiet)
                or any(x<z and a<y for x,y in blocked) or not has_local_harmony(r)):
            continue
        beat_peaks = pulses[bisect_left(pulses,a):bisect_left(pulses,z)]
        rhythmic = any(abs(t-a-round((t-a)/GRID)*GRID)<=42 for t in beat_peaks)
        if not runs or a!=runs[-1][-1][1]:
            runs.append([])
        runs[-1].append((a,z,rhythmic))

    supported = []
    for run in runs:
        if len(run)<4 or run[-1][1]-run[0][0]<3*480:
            continue
        for i,(a,z,_) in enumerate(run):
            x = max(0,min(i-1,len(run)-4))
            if sum(hit for _,_,hit in run[x:x+4])>=3:
                supported.append((a,z))

    supported = _merge(supported)
    restored = []
    for a,z in gaps:
        for x,y in supported:
            lo,hi = max(a,x,anchors[0]),min(z,y,anchors[-1],terminal)
            if lo>=hi:
                continue
            left,right = bisect_right(anchors,lo)-1,bisect_left(anchors,hi)
            if lo-anchors[left]<=8*480 and anchors[right]-hi<=8*480:
                restored.append(dict(start_tick=lo,end_tick=hi))
    return restored


def apply_harmonic_activity(windows, activity):
    if not activity:
        return windows
    cuts = sorted({r[k] for r in (*windows,*activity) for k in ('start_tick','end_tick')})
    result = []
    for a,z in zip(cuts,cuts[1:]):
        state = 'active' if _inside(activity,a) else _inside(windows,a)['state']
        if result and state==result[-1]['state']=='active':
            result[-1]['end_tick'] = z
        else:
            result.append(dict(start_tick=a,end_tick=z,state=state))
    return result


def onset_slot(gate, clock, us, proposed, *, lead=False, bounds=None, barriers=(), cuts=(), grid=GRID):
    """Test the acoustic onset first, then choose a legal grid point in the same playable region."""
    if not within_recording(us, gate.get('quiet_us', ()), gate.get('terminal_start_us')):
        return None
    raw = clock.tick(us/US)
    timeline = gate['timeline_v38']
    def playable(t):
        row = _inside(timeline, t)
        return row and (row['state'] == 'active' or lead and row['state'] == 'lead_only')

    if not playable(max(0, raw)):
        return None
    hard = [(r['start_tick'], r['end_tick']) for r in timeline if r['state'] == 'ambient_rest']
    hard.extend(barriers)
    # Read true rest edges in source time as well as on the score's integer tick axis.
    if any(round(r.get('start_seconds',clock.seconds(r['start_tick']))*US) <= us <
           round(r.get('end_seconds',clock.seconds(r['end_tick']))*US)
           for r in gate.get('source_rest_intervals', ())):
        return None
    a, z = bounds or (0, clock.total_ticks)
    points = (proposed, proposed-grid, proposed+grid)
    active = _inside(timeline,max(0,raw))['state']=='active'
    def rank(t):
        region = _inside(timeline,t)
        return active and (region is None or region['state']!='active'), abs(t-raw), t != proposed, t
    for t in sorted(points, key=rank):
        lo, hi = sorted((max(0, raw), t))
        if (a <= t < z and abs(t-raw) < grid+1e-6 and playable(t)
                and within_recording(round(clock.seconds(t)*US), gate.get('quiet_us', ()), gate.get('terminal_start_us'))
                and not any(x <= hi and lo < y for x, y in hard)
                and not any(lo < x <= hi for x in cuts)):
            return t
    return None


def lead_onset(gate, clock, bars, section, event, *, verified, starts=None):
    """Place a bound polyphonic lead using the same source-time gate as a picked note."""
    from accompaniment_policy import verified_motif
    from instrumental_entry_gate import lead_window
    from instrumental_onset_grid import nearest_onset_slot
    sid = section['section_id']
    sec = event['start_seconds']
    windows = gate['allowed_onset_intervals']
    if verified_motif(event):
        window = lead_window(windows,event,sec)
    else:
        window = next((r for r in windows if not r.get('motif_id') and r.get('section_id',sid)==sid
                       and r.get('start_seconds',clock.seconds(r['start_tick']))<=sec
                       <r.get('end_seconds',clock.seconds(r['end_tick']))),None)
    if window is None:
        return None
    proposed = nearest_onset_slot(clock,sec,bars,window,starts)
    if proposed is None:
        return None
    bounds = (max(section['start_tick'],window['start_tick']),min(section['end_tick'],window['end_tick']))
    return onset_slot(gate,clock,round(sec*US),proposed,lead=verified,bounds=bounds)


def microhole(row, attacks, clock):
    a, z = row['start_tick'], row['end_tick']
    if z-a > 480 or clock.seconds(z)-clock.seconds(a) > .85:
        return False
    start = round(row.get('start_seconds', clock.seconds(a))*US)
    end = round(row.get('end_seconds', clock.seconds(z))*US)
    return any(start<=r['start_us']<end and strong_attack(r) for r in attacks)


def background_duplicate(row, events, accepted):
    if row['family'] not in BACKGROUND:
        return False
    return any(r['id'] in accepted and r['family'] in TARGETS and r['pitch'] == row['pitch']
               and abs(r['start_us']-row['start_us']) <= ATTACK_US
               and r['end_us']-r['start_us']>=45_000 and len(set(r['views']))>=2 for r in events)
