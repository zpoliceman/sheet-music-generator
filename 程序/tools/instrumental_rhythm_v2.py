"""Stabilize projected guitar attacks without editing the vocal clock or chord choices."""
from bisect import bisect_right
from collections import Counter, defaultdict
from copy import deepcopy
from itertools import combinations
from statistics import median

from accompaniment_analysis import SongClock
from accompaniment_arrange import TUNING, grip_info
from guitar_capo import capo_at, fret_at
from guitar_complete_grip_motion import locked_note_ids
from guitar_instrumental_density import build_density_plan, section_step
from guitar_rhythm_beams import beat_ticks, verified_attack_durations
from guitar_section_patterns import PATTERNS
from guitar_song_form import source_digest
from guitar_variable_repeat import guitar_shared_view, measure_timeline
from harmony_v2_playability import protected_indices
from instrumental_rhythm_durations import right_hand_durations
from listening_reviews import for_recording

VERSION = 2  # Also invalidate earlier preparations when quantization rules change.
SOURCE = 'instrumental_rhythm_v2'
KINDS = {'intro', 'interlude', 'outro', 'instrumental'}
FLUX = 'source_local_flux_recovery'


def _melody(note):
    return (note.get('role') == 'instrumental_melody' or bool(note.get('source_melody_id'))
            or bool(note.get('melody_accent')))


def _bed(note):
    return note.get('role') in ('bass', 'harmony') and not _melody(note)


def _distance(raw):
    return min(raw % 240, 240 - raw % 240)


def _grid(tick, start, end, step):
    left = start + ((tick - start) // step) * step
    return [t for t in (left, left + step) if start <= t < end]


def _nearest(ticks, reference):
    return sorted(ticks, key=lambda t: (abs(t - reference), t))


def _forced(tick, reference, slots, melody_ticks):
    if not slots:
        return False
    distance = min(abs(t - reference) for t in slots)
    return any(t != tick and t in melody_ticks and abs(t - reference) == distance for t in slots)


def _fresh_chords(project, guitar):
    """Read the generator's current chord names and choose an exact approved shape."""
    from approved_guitar_grips import approved
    rows = approved() or {}
    charts = guitar.get('fingering_diagrams', [])
    spans = []
    for h in guitar_shared_view(project)['harmony']:
        if h.get('root_pc') is None:
            continue
        a,z = h['start_tick'],h['end_tick']
        boundaries = [a, *(c['start_tick'] for c in guitar.get('configuration',{}).get('capo_segments', [])
                            if a < c['start_tick'] < z), z]
        for start,end in zip(boundaries,boundaries[1:]):
            capo = capo_at(guitar,start)
            key = (h['root_pc']-capo)%12,h['quality'],(h['bass_pc']-capo)%12
            options = rows.get(key)
            if not options:
                continue
            chart = next((d for d in charts if d['start_tick']<=start<d['end_tick']), {})
            frets = {int(s):f for s,f in chart.get('frets',{}).items()}
            shape = options.get(tuple(frets.get(s,-1) for s in range(6,0,-1)))
            if shape is None:
                shape = min(options.values(),key=lambda r:(r['priority'],r['id']))
            hand = {str(6-i):f for i,f in enumerate(shape['frets_6_to_1']) if f>=0}
            spans.append((start,end,dict(h, chord_id=h['id'],capo=capo,frets=hand,grip_id=shape['id'])))
    return spans


class _Score:
    def __init__(self, project):
        self.guitar = project['arrangements']['guitar']
        self.bars = measure_timeline(project)
        self.starts = [b['start_tick'] for b in self.bars]
        self.sections = sorted(project['shared_analysis'].get('sections', []), key=lambda s:s['start_tick'])
        self.section_starts = [s['start_tick'] for s in self.sections]
        vocal = project['accepted_vocal_project']
        self.clock = SongClock(vocal) if vocal['timing'].get('knots') else None
        self.chords = []
        for bar in project.get('harmony_v2', {}).get('measures', []):
            for event in bar['events']:
                self.chords.append((bar['start_tick'] + event['at'],
                                    bar['start_tick'] + event['end_at'], event))
        self.fresh = 'harmony_v2' not in project
        if self.fresh and ('readable_harmony' in self.guitar or 'harmony' in project['shared_analysis']):
            self.chords = _fresh_chords(project,self.guitar)
        self.chord_starts = [row[0] for row in self.chords]
        config = self.guitar.get('configuration', {})
        self.max_fret = config.get('maximum_fret', config.get('max_fret', 20))
        self.max_span = self.guitar.get('configuration', {}).get('maximum_fretted_span', 5)
        expression = self.guitar.get('instrumental_expression',{}).get('report',{})
        self.rests = project.get('instrumental_rhythm_rest_intervals', expression.get('rest_tick_intervals', []))
        flow = self.guitar.get('instrumental_flow',{}).get('report',{})
        self.flow_states = {d['tick']:d['decision'] for d in flow.get('decisions',[])}
        self.flow_ticks = sorted(self.flow_states)
        self.capo_changes = [c['start_tick'] for c in
                             self.guitar.get('configuration', {}).get('capo_segments', [])]
        self.copy_notes = {n['id']: dict(n) for n in self.guitar['notes']}
        self.original = {n['id']: n for n in self.guitar['notes']}
        self.location = {i: (self.bar(n['start_tick']), self.section(n['start_tick']))
                         for i, n in self.original.items()}
        self.drift_bars = set()
        for ident,note in self.original.items():
            b,_ = self.location[ident]
            if (0<=b<len(self.bars) and note['start_tick'] < self.bars[b]['end_tick']
                    and ((note['start_tick']-self.starts[b])%120 or note['end_tick']-note['start_tick']<120)):
                self.drift_bars.add(b)
        self.raw = {i: self.clock.tick(n['source_attack_seconds']) for i,n in self.original.items()
                    if self.clock and isinstance(n.get('source_attack_seconds'), (float, int))}
        self.review_intervals = []
        self.locked_bars = self._locked_bars(project)
        ids = locked_note_ids(self.guitar) | set(self.guitar.get('locked_note_ids', []))
        ids.update(project.get('fixed_rhythm_ids', ()))
        protected = protected_indices(project)
        self.frozen = set()
        regular_ticks = {e['start_tick'] for e in self.guitar.get('attack_events', [])
                         if e.get('right_hand_duration_source') == 'regular_pattern_slot'}
        for index, n in enumerate(self.guitar['notes']):
            ident = n['id']
            b, _ = self.location[ident]
            regular = (n.get('right_hand_duration_source') == 'regular_pattern_slot'
                       or n['start_tick'] in regular_ticks)
            # The chord solver protects every melody against pitch changes. Timing has
            # a separate permission: user locks, review intervals and selected bars.
            if (b in self.locked_bars or ident in ids
                    or (regular and b >= 0 and not self.bars[b].get('listening_rebarred'))
                    or any(a<n['end_tick'] and n['start_tick']<z for a,z in self.review_intervals)
                    or any(n.get(k) for k in ('locked', '_locked', 'lock_fingering','manual_locked',
                                               'user_locked','locked_fields',
                                               'selection_action_id', 'reviewed_pluck_id'))
                    or (not _melody(n) and index in protected)):
                self.frozen.add(ident)
        self.profiles = self._profiles(project)
        mixed_eighth_bars = {
            b for b, bar in enumerate(self.bars)
            if any(p['base_step'] == 240 and p['start_tick'] < bar['end_tick']
                   and bar['start_tick'] < p['end_tick']
                   and (bar['start_tick'] < p['start_tick'] or p['end_tick'] < bar['end_tick'])
                   for p in self.profiles.values())}
        self.eighth_targets = set()
        for ident, n in self.original.items():
            b, j = self.location[ident]
            if b < 0 or not _bed(n) or ident in self.frozen:
                continue
            offset = n['start_tick'] - self.starts[b]
            if offset % 240 == 0:
                continue
            pattern = PATTERNS.get(n.get('right_hand_pattern_id'), {})
            if (b in mixed_eighth_bars and n.get('onset_origin') in (FLUX, 'observed')
                    and n.get('right_hand_duration_source') != 'regular_pattern_slot'
                    and n['start_tick'] not in regular_ticks):
                self.eighth_targets.add(ident)
            elif self.bars[b].get('listening_rebarred') and (
                    pattern.get('step') == 240 or
                    (not pattern and offset % 120 and j in self.stable_vocal_eighths)):
                self.eighth_targets.add(ident)
        self.changes = Counter()

    def bar(self, tick):
        return bisect_right(self.starts, tick) - 1

    def section(self, tick):
        j = bisect_right(self.section_starts, tick) - 1
        return j if j >= 0 and tick < self.sections[j]['end_tick'] else -1

    def chord(self, tick):
        j = bisect_right(self.chord_starts, tick) - 1
        return self.chords[j][2] if j >= 0 and tick < self.chords[j][1] else None

    def available_onset(self, old_tick, tick):
        if old_tick == tick:
            return True
        state = self.flow_states.get(tick)
        if state == 'source_rest':
            return False
        if state == 'terminal_ringout':
            # The flow analysis forbids *adding* a lower-string fill during decay.
            # An existing pluck inside that same decay may move earlier, towards
            # the beat. Never advance across a rest or extend activity farther out.
            start = bisect_right(self.flow_ticks, tick)
            end = bisect_right(self.flow_ticks, old_tick)
            return tick < old_tick and all(self.flow_states[t] == state for t in self.flow_ticks[start:end])
        return True

    def _locked_bars(self, project):
        selected = self.guitar.get('selected_pattern_actions', [])
        bars = set()
        for event in selected:
            a = event['start_tick']
            z = event.get('end_tick', a + max(1,event.get('action_span_ticks',1)))
            self.review_intervals.append((a,z))
            bars.update(range(self.bar(a), self.bar(z-1)+1))
        bars.update(self.bar(n['start_tick']) for n in self.guitar['notes']
                    if n.get('selection_action_id') or n.get('reviewed_pluck_id'))
        keys = set(self.guitar.get('applied_picking_reviews', []))
        if keys:
            records = for_recording(project['shared_analysis'].get('input_binding', {}))
            for review in records.get('picking_reviews', []):
                if review['key'] in keys:
                    self.review_intervals.append((review['start_tick'],review['end_tick']))
                    bars.update(range(self.bar(review['start_tick']), self.bar(review['end_tick'] - 1) + 1))
        return bars

    def _profiles(self, project):
        vocal = project['accepted_vocal_project']
        shared = project['shared_analysis']
        density = build_density_plan(shared, vocal, {**self.guitar,
                    'attack_events': self.guitar.get('attack_events', [])})
        stable_eighth_starts = {s['start_tick'] for s in density['vocal_profiles']
                                if s['reliable'] and s['step_ticks'] == 240}
        self.stable_vocal_eighths = {j for j,s in enumerate(self.sections)
                                    if s['kind'] == 'vocal' and s['start_tick'] in stable_eighth_starts}
        result = {}
        for j,s in enumerate(self.sections):
            if s['kind'] not in KINDS:
                continue
            notes = [n for i,n in self.original.items() if self.location[i][1] == j
                     and self.location[i][0] >= 0 and n['start_tick']<self.bars[self.location[i][0]]['end_tick']]
            by_bar = defaultdict(set)
            groove_attacks = defaultdict(set)
            melody_ticks = {n['start_tick'] for n in notes if _melody(n)}
            strong = melody = bed = groove = full_active_bars = active_beats = 0
            bed_ticks = set()
            for n in notes:
                t = n['start_tick']
                b, _ = self.location[n['id']]
                start = self.starts[b]
                if n.get('onset_origin') != FLUX:
                    by_bar[b].add(t)
                    bed += _bed(n)
                    if _bed(n):
                        bed_ticks.add(t)
                    # A doubled lead or a generated fill cannot establish an independent
                    # sixteenth-note accompaniment groove. Use the recorded attack time
                    # where available to exclude near-eighth quantization jitter.
                    raw = self.raw.get(n['id'])
                    if ((t-start)%240 == 0 or
                        (_bed(n) and t not in melody_ticks and
                         n.get('onset_origin') in ('observed',None) and
                         (raw is None or _distance(raw-start)>=74))):
                        groove_attacks[b].add(t)
                if _melody(n):
                    melody += 1
                    raw = self.raw.get(n['id'])
                    strong += bool((t - start) % 240 and (
                        (raw is not None and _distance(raw-start) >= 72)
                        or _forced(t, raw if raw is not None else t,
                                   _grid(t, start, self.bars[b]['end_tick'], 240), melody_ticks)))
            off_quarter = 0
            compound = False
            for b,bar in enumerate(self.bars):
                a,z = bar['start_tick'],bar['end_tick']
                if z <= s['start_tick'] or s['end_tick'] <= a:
                    continue
                num, den = bar['meter']
                compound |= den == 8 and num >= 6 and num % 3 == 0
                times = by_bar[b]
                pulse = beat_ticks(bar['meter'])
                active_beats += len({(t-a)//pulse for t in times})
                off_quarter += sum((t-a)%480 != 0 for t in times)
                if bar.get('pickup') or a < s['start_tick'] or z > s['end_tick'] or z-a != num*1920//den:
                    continue
                full_active_bars += bool(times)
                beats = defaultdict(set)
                for t in times:
                    offsets = beats[(t-a)//pulse]
                    if t in groove_attacks[b]:
                        offsets.add((t-a)%pulse)
                dense = sum(len([x for x in offsets if x%120 == 0]) >= 3 for offsets in beats.values())
                groove += dense >= 2 and dense * 2 >= len(beats)
            adjacent = section_step(density, s, density['global_density']['step_ticks'])
            if s['kind'] == 'instrumental':
                stable = [p for p in density['vocal_profiles'] if p['reliable']]
                if stable:
                    nearest = min(stable,key=lambda p:max(0,p['start_tick']-s['end_tick'],
                                                           s['start_tick']-p['end_tick']))
                    adjacent = nearest['step_ticks']
            step = 240
            if not compound:
                if groove >= 2 and 2*groove >= full_active_bars:
                    step = 120
                elif adjacent == 480 and off_quarter <= .1 * sum(map(len, by_bar.values())):
                    step = 480
            # Count a simultaneous bass and chord as one pluck for pulse density,
            # but as two notes for melody-to-accompaniment prominence.
            sparse_bed = len(bed_ticks) <= active_beats and melody >= max(1,2*bed)
            solo = melody >= 6 and (strong >= .30*melody or sparse_bed)
            result[j] = dict(kind=s['kind'], start_tick=s['start_tick'], end_tick=s['end_tick'],
                             base_step=step, texture='solo_lead_prominent' if solo else 'accompaniment_arpeggio',
                             melody_notes=melody, strong_melody_notes=strong, groove_bars=groove)
        return result

    def domain(self, ident):
        b,j = self.location[ident]
        n = self.original[ident]
        if (b < 0 or b >= len(self.bars) or n['start_tick'] >= self.bars[b]['end_tick']
                or b in self.locked_bars or ident in self.frozen):
            return None
        if j in self.profiles or b in self.drift_bars or ident in self.eighth_targets:
            return b,j
        return None


class _Playing:
    """Index sounding intervals by bar. Trial placements never mutate notes before acceptance."""
    def __init__(self, score):
        self.score = score
        self.buckets = defaultdict(list)
        self.live = {}
        self.releaseable = set()

    def insert(self, note, movable=False):
        self.live[note['id']] = note
        for b in range(self.score.bar(note['start_tick']), self.score.bar(note['end_tick']-1) + 1):
            self.buckets[b].append(note)
        if movable:
            self.releaseable.add(note['id'])

    def nearby(self, start, end):
        rows = {}
        for b in range(self.score.bar(start), self.score.bar(end-1) + 1):
            for n in self.buckets[b]:
                if n['start_tick'] < end and start < n['end_tick']:
                    rows[n['id']] = n
        return list(rows.values())

    def sounding(self, group, tick):
        hand = {n['string']: fret_at(n, self.score.guitar, tick) for n in group}
        return (len(group) == len(hand) and all(0 <= f <= self.score.max_fret for f in hand.values())
                and grip_info(hand, self.score.max_span) is not None)

    def fit(self, note, neighbors, release_melody):
        t, end = note['start_tick'], note['end_tick']
        sounding = [n for n in neighbors if n['start_tick'] <= t < n['end_tick']]
        held = [n for n in sounding if n['id'] in self.releaseable and n['start_tick']+120 <= t
                and (_bed(n) or release_melody or n['string'] == note['string'])]
        for size in range(len(held)+1):
            for cut in combinations(held,size):
                drop = {n['id'] for n in cut}
                if not self.sounding([note]+[n for n in sounding if n['id'] not in drop],t):
                    continue
                # Future attacks or a capo change may shorten this sustain.
                probes = {n['start_tick'] for n in neighbors if t < n['start_tick'] < end}
                probes.update(c for c in self.score.capo_changes if t < c < end)
                stop = end
                for at in sorted(probes):
                    group = [n for n in neighbors if n['id'] not in drop and n['start_tick']<=at<n['end_tick']]
                    if not self.sounding([note]+group, at):
                        stop = t + (at-t)//120*120
                        break
                if stop-t >= 120:
                    return stop,cut
        return None

    def place(self, ident, tick, *, lead=False, release_melody=False):
        score = self.score
        old = score.original[ident]
        chord = score.chord(tick)
        if not score.available_onset(old['start_tick'], tick):
            return False
        if any(a<=tick<z for a,z in score.rests):
            return False
        capo = capo_at(score.guitar, tick)
        if lead and capo != capo_at(score.guitar, old['start_tick']):
            return False
        if lead or chord is None:
            if not lead and tick != old['start_tick']:
                return False
            options = [(old['string'],old['fret'])]
        else:
            options = [(int(s),f) for s,f in chord['frets'].items() if 0 <= f <= score.max_fret]
            if score.fresh and tick == old['start_tick']:
                options = list(dict.fromkeys([(old['string'],old['fret']), *options]))
        end = max(tick+120,old['end_tick'])
        end = min((a for a,z in score.rests if tick < a < end),default=end)
        if end-tick < 120:
            return False
        # Do not carry a retimed final attack beyond its original musical endpoint unless
        # the rebar scaling itself made its duration shorter than one sixteenth.
        neighbors = self.nearby(tick, end)
        best = None
        for string,fret in options:
            pitch = TUNING[string]+capo+fret
            if lead and pitch != old['pitch_midi']:
                continue
            candidate = dict(old, start_tick=tick, end_tick=end, string=string, fret=fret, pitch_midi=pitch)
            fit = self.fit(candidate, neighbors, release_melody)
            if fit is None:
                continue
            stop,cut = fit
            rank = (sum(_melody(n) for n in cut), len(cut),
                    string != old['string'] or fret != old['fret'],
                    bool(chord and old['role']=='bass' and pitch%12 != chord.get('bass_pc')),
                    abs(pitch-old['pitch_midi']), end-stop, abs(string-old['string']), string)
            if best is None or rank < best[0]:
                best = rank,candidate,stop,cut
        if best is None:
            return False
        _,candidate,stop,cut = best
        for n in cut:
            n['end_tick'] = tick
            score.changes['sustain_releases'] += 1
        candidate['end_tick'] = stop
        if stop != old['end_tick']:
            score.changes['sustain_edits'] += 1
        if tick != old['start_tick']:
            score.changes['melody_snaps' if lead else 'accompaniment_snaps'] += 1
            if chord and 'chord_id' in candidate:
                candidate['chord_id'] = chord.get('chord_id')
        if (candidate['string'],candidate['fret']) != (old['string'],old['fret']):
            score.changes['refingerings'] += 1
            if chord and 'finger' in candidate and chord.get('grip_id'):
                from approved_guitar_grips import approved
                rows = approved().get(((chord['root_pc']-capo)%12,chord['quality'],(chord['bass_pc']-capo)%12),{})
                row = rows.get(tuple(chord['frets'].get(str(s),-1) for s in range(6,0,-1)))
                if row:
                    candidate['finger'] = row['建议手指_按弦号'].get(str(candidate['string']),0)
        self.insert(candidate, movable=True)
        return True


def _place_leads(score, playing, leads):
    original_times = defaultdict(list)
    motifs = defaultdict(set)
    for i,n in score.original.items():
        if _melody(n):
            b,j = score.location[i]
            original_times[n['start_tick']].append(i)
            motifs[j,n['start_tick']-score.starts[b]].add(b)
    times = sorted(original_times)
    # Reserve one legal slot for every remaining distinct melody attack. Rebar
    # rounding can put several attacks halfway between grid lines in succession.
    # A local forward-only tie break would strand the final note of such a run.
    latest = {}
    ceiling = float('inf')
    for tick in reversed(times):
        ids = original_times[tick]
        b, section = score.location[ids[0]]
        if all(i in leads for i in ids) and (tick-score.starts[b])%120:
            slots = _grid(tick,score.starts[b],score.bars[b]['end_tick'],120)
            ceiling = max((t for t in slots if t<ceiling and score.section(t)==section),
                          default=float('-inf'))
        else:
            ceiling = tick
        latest[tick] = ceiling
    occupied = set(times)
    last = float('-inf')
    for index,t in enumerate(times):
        ids = original_times[t]
        if not any(i in leads for i in ids):
            last = t
            continue
        first = next(i for i in ids if i in leads)
        b,j = score.location[first]
        bar = score.bars[b]
        a,z = bar['start_tick'],bar['end_tick']
        profile = score.profiles.get(j,{})
        recorded = [score.raw[i] for i in ids if i in score.raw]
        reference = median(recorded) if recorded else t
        fine = sorted(_grid(t,a,z,120),key=lambda slot:(abs(t-slot),abs(reference-slot),slot))
        eighths = _grid(t,a,z,240)
        if (t-a)%120 == 0:
            fine = [t]
        coarse = []
        if profile.get('base_step') == 240 and (t-a)%240:
            threshold = 74 if profile['texture'] == 'solo_lead_prominent' else 85
            keep = any(_forced(t,score.raw.get(i,t),eighths,occupied)
                       or (i in score.raw and _distance(score.raw[i]-a) >= threshold)
                       or (i not in score.raw and len(motifs[j,t-a])>1) for i in ids)
            if not keep:
                coarse = _nearest(eighths,reference)
        next_tick = times[index+1] if index+1 < len(times) else float('inf')
        options = list(dict.fromkeys(coarse+fine))
        # A simultaneous protected melody pins the whole attack.
        if any(i not in leads for i in ids):
            options = [t]
        chosen = None
        for target in options:
            if (not last < target < next_tick or score.section(target) != j or
                    ((t-a)%120 and target > latest[t])):
                continue
            # Test simultaneous pitches as a group; a rejected candidate must not
            # shorten a ringing note or leave any member at a speculative tick.
            if len(ids) == 1:
                if playing.place(first,target,lead=True):
                    chosen = target
                    break
            else:
                from copy import deepcopy
                trial = _Playing(score)
                for n in deepcopy(list(playing.live.values())):
                    trial.insert(n, n['id'] in playing.releaseable)
                counts = score.changes.copy()
                if all(trial.place(i,target,lead=True) for i in ids if i in leads):
                    playing.live,playing.buckets,playing.releaseable = trial.live,trial.buckets,trial.releaseable
                    chosen = target
                    break
                score.changes = counts
        if chosen is None:
            raise ValueError(f'无法保持器乐旋律的音高、顺序及十六分拍格：{first}，起音 {t}')
        occupied.discard(t)
        occupied.add(chosen)
        last = chosen


def _place_bed(score, playing, beds):
    clean, pending = [], []
    for i in beds:
        b,j = score.location[i]
        t = score.original[i]['start_tick']
        step = score.profiles[j]['base_step'] if j in score.profiles else 120
        (pending if i in score.eighth_targets or (t-score.starts[b])%step else clean).append(i)

    def priority(i):
        n = score.original[i]
        return (n['role']!='bass', n.get('onset_origin') not in ('observed',None),
                n.get('onset_origin')==FLUX, n['start_tick'],i)

    def occupied(tick):
        return any(n['start_tick']==tick for n in playing.nearby(tick,tick+1))

    # Existing on-grid attacks take precedence over every optional displacement.
    for i in sorted(clean,key=lambda i:(score.original[i]['start_tick'], priority(i))):
        tick = score.original[i]['start_tick']
        if not playing.place(i,tick) and not playing.place(i,tick,release_melody=True):
            if not occupied(tick):
                raise ValueError(f'原有伴奏起音 {i} 在 {tick} 无可用指法')
            score.changes['redundant_chord_tones'] += 1

    # In a rebarred vocal part, do not pass a distinct attack which was already
    # placed on the opposite side. Multiple strings on one old attack may coincide.
    placed = defaultdict(list)
    for i in clean:
        if i in playing.live:
            placed[score.location[i]].append((score.original[i]['start_tick'],playing.live[i]['start_tick']))
    for i in sorted(pending,key=priority):
        n = score.original[i]
        t = n['start_tick']
        b,j = score.location[i]
        a,z = score.starts[b],score.bars[b]['end_tick']
        profile = score.profiles.get(j)
        step = profile['base_step'] if profile and i not in score.eighth_targets else 240
        drift = (t-a)%120 != 0
        if drift:
            step = max(240,step)
        candidates = _grid(t,a,z,step)
        if (drift and i not in score.eighth_targets and (not profile or profile['base_step']==120) and len(candidates) == 2
                and all(occupied(at) for at in candidates)):
            candidates += _grid(t,a,z,120)
        for at in _nearest(set(candidates),t):
            if score.section(at) != j and i not in score.eighth_targets:
                continue
            if not profile and any((old-t)*(new-at)<0 for old,new in placed[b,j]):
                continue
            group = [v for v in playing.nearby(at,at+1) if v['start_tick']==at]
            if group and (i in score.eighth_targets or n['role']!='bass' or any(v['role']=='bass' for v in group)):
                continue
            if playing.place(i,at):
                placed[b,j].append((t,at))
                break
        else:
            score.changes['redundant_off_grid_notes'] += 1


def _update_events(score, guitar, playable):
    groups = defaultdict(lambda: defaultdict(list))
    for n in guitar['notes']:
        groups[score.bar(n['start_tick'])][n['start_tick']].append(n)
    touched = set()
    for b,bar in enumerate(score.bars):
        if b not in score.locked_bars and (b in score.drift_bars or
                any(s['start_tick'] < bar['end_tick'] and bar['start_tick'] < s['end_tick']
                    for s in score.profiles.values())):
            touched.add(b)
    touched.update(score.location[i][0] for i in playable)
    # A boundary pluck can begin and end on the vocal side. Remove its old
    # event even when dropped, and bind any new slot to its live note IDs.
    boundary_ticks = {score.original[i]['start_tick'] for i in playable & score.eighth_targets}
    boundary_ticks.update(n['start_tick'] for n in guitar['notes'] if n['id'] in score.eighth_targets)
    # Mixed bars have one physical beat grid but the ordinary vocal pattern keeps
    # its own event records and its own explicit slot lengths.
    def rebuild(t):
        b,j = score.bar(t), score.section(t)
        return b in touched and (j in score.profiles or b in score.drift_bars or t in boundary_ticks)
    old = guitar.get('attack_events', [])
    previous = {e['start_tick']:e for e in old}
    events = [e for e in old if not rebuild(e['start_tick'])]
    for b in sorted(touched):
        bar = score.bars[b]
        by_tick = groups[b]
        durations = right_hand_durations(bar['start_tick'],bar['end_tick'],bar['meter'],
                                         bool(bar.get('pickup')),by_tick)
        for t,notes in by_tick.items():
            if not rebuild(t):
                continue
            if any(n['id'] in score.frozen for n in notes):
                if t in previous:
                    event = previous[t]
                    # A protected lead may share a pluck with a movable fill.
                    # Preserve the gesture, but bind it to the surviving notes at t.
                    if 'note_ids' in event:
                        current = {n['id'] for n in notes}
                        kept = [i for i in event['note_ids'] if i in current]
                        if len(kept) != len(event['note_ids']):
                            event = dict(event, note_ids=kept + sorted(current.difference(kept)))
                    events.append(event)
                continue
            chord = score.chord(t)
            fields = dict(right_hand_duration_ticks=durations[t], right_hand_duration_source=SOURCE)
            for n in notes:
                n.update(fields)
            note_ids = sorted(n['id'] for n in notes)
            prior = previous.get(t,{})
            event = dict(prior) if sorted(prior.get('note_ids',[])) == note_ids else {}
            event.update(start_tick=t, chord_id=chord.get('chord_id') if chord else None,
                         note_ids=note_ids, **fields)
            if not event.get('kind'):
                event.update(kind='arpeggio' if len(notes)>1 else 'melody',source=SOURCE,
                             onset_origin=SOURCE, stroke=None)
            events.append(event)
    guitar['attack_events'] = sorted(events,key=lambda e:e['start_tick'])
    verified_attack_durations(guitar)


def _refresh_guides(project):
    harmony = project.get('harmony_v2',{})
    if not harmony.get('version') or 'approved_guide_changes' not in project['arrangements']['guitar']:
        return
    from approved_guitar_grips import approved, approved_fingering
    from harmony_v2_guitar import _sync_guides
    rows = {r['id']:r for shapes in approved().values() for r in shapes.values()}
    charts = {}
    for m in harmony['measures']:
        for e in m['events']:
            charts[e['chord_id']] = approved_fingering(rows[e['grip_id']])
            charts[e['chord_id']].update({k:e[k] for k in ('chord_id','root_pc','quality','bass_pc',
                                          'sounding_name','shape_name','capo','grip_id','frets')})
            charts[e['chord_id']].update(simplified=False, omitted_pitch_classes=[])
    project['arrangements']['guitar']['approved_guide_changes'] = {}
    _sync_guides(project, charts)
    guitar = project['arrangements']['guitar']
    # 原始谱行和网页验收按指型图编号读弦品。一个和弦窗内的各次扫弦共用同一张图。
    if guitar.get('pure_strum_sections'):
        from instrumental_pure_strum import sweep_diagrams
        guitar['fingering_diagrams'] = sweep_diagrams(guitar,charts)
        # 字尾越过标注分段后，原演唱和弦图继续覆盖同一指型下的交界动作。
        for event in guitar['default_pattern_actions']:
            if not event.get('transition_section_id'):
                continue
            t = event['start_tick']
            end = t+event['action_span_ticks']
            diagram = next((d for d in guitar['fingering_diagrams'] if d.get('section')=='vocal'
                            and d.get('chord_id')==event['chord_id'] and d['start_tick']<=t),None)
            if diagram is None:
                raise ValueError(f'交界扫弦缺少已核实指型 {t}')
            diagram['end_tick'] = max(diagram['end_tick'],end)


def _verify_final_attacks(project, arrangement):
    """Keep the source-confirmed timing and check both ends on the printed clock."""
    import accompaniment_policy as policy
    version = arrangement.get('pure_strum_policy_version', 1)
    if policy.enabled(arrangement) and version != policy.pure_strum_policy_for(arrangement[policy.KEY]):
        raise ValueError('器乐纯扫弦版本与伴奏策略不一致')
    pure_strum = policy.pure_strum_module(version)
    guitar = project['arrangements']['guitar']
    timeline = (arrangement['replay']['evidence']['accompaniment_v38']['plan']['effective_sections']
                if version==4 else project['shared_analysis'].get('sections', []))
    sections = [s for s in timeline if s['kind'] in KINDS]
    rests = [(r['start_tick'], r['end_tick']) for r in arrangement['rest_intervals']]
    tails = [(r['start_tick'], r['end_tick']) for r in arrangement['ringout_intervals']]
    allowed = arrangement.get('allowed_onset_intervals')
    protected = set(arrangement.get('protected_note_ids', ()))
    generated = {d['id'] for d in arrangement.get('diagnostics', ())}
    onsets = defaultdict(set)
    by_id = {}
    for n in guitar['notes']:
        t, z = n['start_tick'], n['end_tick']
        onsets[t].add(n['id'])
        if n['id'] in by_id:
            raise ValueError(f"重复的吉他音符编号 {n['id']}")
        by_id[n['id']] = n
        if any(t < b and a < z for a, b in rests):
            raise ValueError(f"音符 {n['id']} 在确认休止内发声")
        if any(a <= t < b for a, b in tails):
            raise ValueError(f"音符 {n['id']} 在尾响区重新起音")
        instrumental = any(s['start_tick'] <= t < s['end_tick'] for s in sections)
        if instrumental and not 0 <= n['fret'] <= 12:
            raise ValueError(f"器乐音 {n['id']} 超出 0–12 品")
        if (allowed is not None and n['id'] not in protected and n.get('source')!='instrumental_pure_strum'
                and (instrumental or n['id'] in generated or n.get('instrumental_arrangement_v2'))
                and not any(r['start_tick'] <= t < r['end_tick'] for r in allowed)):
            raise ValueError(f"新增音符 {n['id']} 的起音不在允许区间")
    events = defaultdict(list)
    for event in guitar.get('attack_events', []):
        t = event['start_tick']
        events[t].append(event)
        if any(a <= t < b for a, b in rests + tails):
            raise ValueError(f'受门控保护的位置 {t} 仍有拨弦动作')
        ids = set(event.get('note_ids') or ())
        if not ids:
            raise ValueError(f'右手动作 {t} 没有关联音符')
        if not ids <= onsets[t]:
            raise ValueError(f'右手动作 {t} 引用了其他位置的音')
    for d in arrangement.get('diagnostics', []):
        if d.get('melody_accent') and (d['id'] not in by_id or any(
                by_id[d['id']].get(key) != d[key]
                for key in ('start_tick', 'pitch_midi', 'velocity', 'melody_accent'))):
            raise ValueError(f"原曲重音 {d['id']} 与最终动作不符")
    for group in arrangement.get('strum_groups', []):
        if not any(e.get('kind') in ('strum','sweep') and set(e.get('note_ids', [])) == set(group['note_ids'])
                   for e in events[group['start_tick']]):
            raise ValueError(f"扫弦组 {group['start_tick']} 的音符未绑定在同一动作")
    if version in (3,4):
        from strum_effective_gate import derive,grip_boundaries
        chords = [dict(e,start_tick=b['start_tick']+e['at']) for b in project['harmony_v2']['measures'] for e in b['events']]
        boundaries = grip_boundaries(chords,guitar)
        actual = derive(arrangement['original_gate'],[e for e in guitar['default_pattern_actions']
                        if e['pattern_id']==pure_strum.PATTERN],SongClock(project['accepted_vocal_project']),
                        arrangement['pure_strum_protected'],boundaries)
        if any(arrangement[k]!=v for k,v in actual.items()):
            raise ValueError('已确认的器乐扫弦与有效门控不符')
    if version==4:
        from accompaniment_plan_v38 import allowed
        from guitar_pattern_performance import performance_notes
        timeline = arrangement['effective_gate']['timeline_v38']
        for n in performance_notes(guitar):
            if not policy.locked(guitar,n) and not allowed(timeline,n['start_tick'],n.get('role')=='instrumental_melody' or n.get('verified_lead')):
                raise ValueError(f"吉他实际起音越过共享门控 {n['id']}")
    pure_strum.verify(guitar,arrangement,by_id,events)
    verified_attack_durations(guitar)


def prepare_default_instrumentals(project, *, source_dir, repeat_plan=None, cache_dir=None,
                                  bound_evidence=None, position_profile=None, legacy_fingering=False,
                                  legacy_right_hand=False, offline_replay=False,
                                  voice_policy_version=None, ymt3_policy="auto",
                                  accompaniment_policy_version=None, frozen_performance=None,
                                  vocal_strum_evidence=None, strum_evidence=None, observation_replay=None,
                                  reentry_sections=None, reproject_bars=False, bound_spacing=None):
    """Shared post-harmony entry for fresh generation and both default print modes."""
    from harmony_v2_guitar import apply
    from instrumental_arrangement_v2 import rebuild_instrumentals_v2, restore_derived_guitar_layers
    from guitar_performance_actions import validate_effective_bindings

    from guitar_pattern_selection import has_selection
    if has_selection(project) or 'guitar' not in project.get('arrangements', {}):
        return
    work = deepcopy(project)
    previous_evidence = work.get('instrumental_arrangement_v2', {}).get('replay', {}).get('evidence', {})
    prior = work['arrangements']['guitar'].get('instrumental_voice_replay')
    import accompaniment_policy as policy
    source_evidence = bound_evidence or previous_evidence or (prior or {}).get('instrumental_evidence',{})
    if policy.enabled(source_evidence):
        if accompaniment_policy_version is None:
            accompaniment_policy_version = source_evidence[policy.KEY]
        elif source_evidence[policy.KEY] != accompaniment_policy_version:
            raise ValueError('不能重新标记已绑定的伴奏策略')
    elif (accompaniment_policy_version is None and voice_policy_version is None and not source_evidence
          and not (legacy_right_hand or legacy_fingering or offline_replay) and policy.new_recording(work)):
        accompaniment_policy_version = policy.CURRENT
    if observation_replay is not None:
        source_policy = observation_replay.get(policy.KEY)
        if (source_evidence or not offline_replay or not policy.uses_precise_plan(accompaniment_policy_version)
                or not policy.uses_shared_plan(source_policy)
                or policy.uses_v312_plan(source_policy) and not policy.uses_v312_plan(accompaniment_policy_version)
                or policy.uses_v311_plan(source_policy) and not policy.uses_v311_plan(accompaniment_policy_version)
                or policy.uses_v310_plan(source_policy) and not policy.uses_v310_plan(accompaniment_policy_version)):
            raise ValueError('离线重编需要与目标伴奏策略兼容的已绑定原始观测')
    shared_plan = policy.uses_shared_plan(accompaniment_policy_version)
    acoustic = (accompaniment_policy_version is not None
                and policy.uses_vocal_strum(accompaniment_policy_version))
    if accompaniment_policy_version is not None:
        expected_voice = policy.voice_for(accompaniment_policy_version)
        if voice_policy_version is not None and voice_policy_version != expected_voice:
            raise ValueError('伴奏与声部版本不一致')
        voice_policy_version = expected_voice
    transcribed = policy.uses_transcribed_strum(accompaniment_policy_version)
    collected = []
    def observe(*args):
        from accompaniment_observations_v38 import capture
        collected.append(capture(*args))
    if transcribed:
        from strum_transcription_evidence import extract_evidence as extract_full, validate_evidence as validate_full
        if prior:
            bound_evidence = bound_evidence or prior.get('instrumental_evidence')
            strum_evidence = strum_evidence or prior.get('strum_evidence')
            vocal_strum_evidence = vocal_strum_evidence or prior.get('vocal_strum_evidence')
        if not offline_replay and not prior and not bound_evidence and strum_evidence is None:
            strum_evidence,vocal_strum_evidence = extract_full(
                work['shared_analysis'],source_dir=source_dir,cache_dir=cache_dir,
                **(dict(observe=observe) if shared_plan else {}))
        validate_full(strum_evidence,work['shared_analysis'],vocal_strum_evidence,bound_evidence)
    elif strum_evidence is not None:
        raise ValueError('旧版伴奏不能绑定逐声扫弦证据')
    if acoustic and (legacy_right_hand or legacy_fingering or ymt3_policy=='off'
                     or offline_replay and bound_evidence is None and observation_replay is None):
        raise ValueError(f'伴奏 {accompaniment_policy_version} 需要完整的四视图和右手重放材料')
    if not acoustic and vocal_strum_evidence is not None:
        raise ValueError('伴奏策略不支持演唱扫弦证据')
    if (not offline_replay and accompaniment_policy_version == '3.3' and prior and previous_evidence
            and 'accompaniment_policy_version' not in previous_evidence
            and (bound_evidence is None or bound_evidence == previous_evidence)):
        from instrumental_finalization_v2 import replay_final_project
        from guitar_performing_score import build
        args = work['shared_analysis'], work['accepted_vocal_project'], work['arrangements']['guitar']
        upgraded, _ = replay_final_project(*args, upgrade_accompaniment=True)
        work.update(upgraded)
        work.pop('guitar_performance_edition', None)
        form = build(work)
        if form:
            work['guitar_performance_edition'] = form
        project.clear()
        project.update(work)
        return
    if (not offline_replay and accompaniment_policy_version == '3.3' and previous_evidence and bound_evidence == previous_evidence
            and not frozen_performance):
        from accompaniment_policy import freeze
        frozen_performance = freeze(work['arrangements']['guitar'])
    previous = restore_derived_guitar_layers(work)
    native = work['accepted_vocal_project']['timing'].get('measure_timeline', [])
    plan = dict(repeat_plan or {})
    plan.setdefault('instrumental_source_timeline', native)
    plan['recover_instrumental_prefix'] = True
    if shared_plan:
        from accompaniment_plan_v38 import prepare
        reviewed = None
        saved_evidence = bound_evidence or observation_replay
        if saved_evidence is not None:
            packet = saved_evidence.get('accompaniment_v38',{})
            if packet.get('plan',{}).get('clock_digest')==saved_evidence['clock_digest']:
                from harmony_v2_guitar import _digest
                if not prior and not previous_evidence and packet.get('listening_seed'):
                    reviewed = packet['listening_seed']
                    work.update(deepcopy(reviewed))
                elif _digest(work['accepted_vocal_project']['timing'])==saved_evidence['clock_digest']:
                    reviewed = packet.get('listening_seed')
        elif work['accepted_vocal_project'].get('inputs',{}).get('mix_audio_sha256'):
            from listening_meter_projection import project_score
            from listening_score_decisions import apply_decisions
            projected = project_score(work)
            if apply_decisions(work) or projected:
                reviewed = deepcopy({k:work[k] for k in ('accepted_vocal_project','shared_analysis','arrangements')})
        prepare(work,strum_evidence,collected,bound_evidence,source_dir,reviewed,
                protocol=policy.performance_protocol_for(accompaniment_policy_version),
                source_snapshot=observation_replay['accompaniment_v38'] if observation_replay else None,
                reproject_bars=reproject_bars)
        # 以下步骤在私有分段视图中确定和声图、右手窗口、器乐证据和技巧。
        # 定稿前恢复原分析，重放时从签入快照的实测材料重算这个视图。
        nominal = work['shared_analysis']
        effective = work['accompaniment_v38']['plan']['effective_sections']
        work['shared_analysis'] = dict(nominal,sections=effective)
    apply(work, repeat_plan=plan)
    if acoustic:
        from vocal_guitar_strum_evidence import extract_evidence, validate_evidence
        if not offline_replay and vocal_strum_evidence is None and prior:
            vocal_strum_evidence = prior.get('vocal_strum_evidence')
        if vocal_strum_evidence is None and not offline_replay and not (prior or bound_evidence):
            vocal_strum_evidence = extract_evidence(work['shared_analysis'],source_dir=source_dir,cache_dir=cache_dir)
        validate_evidence(vocal_strum_evidence,work['shared_analysis'],bound_evidence)
    if not legacy_right_hand:
        from default_guitar_realization import apply_default_right_hand
        right = policy.right_hand_for(accompaniment_policy_version) if accompaniment_policy_version is not None else 'v2.0'
        if bound_spacing is not None:
            work['_bound_picking_spacing'] = bound_spacing[0]
        apply_default_right_hand(work,policy_version=right,vocal_strum_evidence=vocal_strum_evidence,
                                 strum_evidence=strum_evidence)
    right_plan = work['arrangements']['guitar'].get('default_right_hand_plan',{})
    fresh_route = transcribed or (policy.uses_continuity(accompaniment_policy_version)
                   and right_plan.get('continuity_evidence',{}).get('qualified'))
    if fresh_route:
        # 旧的共用小节可能横跨刚保留的拨弦。先按实际演奏编配，整曲定稿后再选反复。
        plan.pop('blocks',None)
    if offline_replay and bound_evidence is None and observation_replay is None:
        # The original preparation had no instrumental evidence. Do not let
        # subsequently installed recordings or caches change its fallback.
        report = dict(status='no_bound_evidence')
    else:
        report = rebuild_instrumentals_v2(work, source_dir=source_dir, cache_dir=cache_dir,
                                         voice_policy_version=voice_policy_version, ymt3_policy=ymt3_policy,
                                         accompaniment_policy_version=accompaniment_policy_version,
                                         frozen_performance=frozen_performance, repeat_plan=plan,
                                         bound_evidence=bound_evidence, position_profile=position_profile,
                                         _restored=True, _previous=previous, legacy_fingering=legacy_fingering,
                                         legacy_right_hand=legacy_right_hand,strum_evidence=strum_evidence,
                                         observation_replay=observation_replay,reentry_sections=reentry_sections)
    if acoustic:
        if report['status'] != 'rebuilt':
            raise ValueError(f'伴奏 {accompaniment_policy_version} 缺少绑定的器乐报告')
        validate_evidence(vocal_strum_evidence,work['shared_analysis'],report['replay']['evidence'])
    if previous and report['status'] != 'rebuilt':
        return
    if shared_plan:
        work.pop('accompaniment_v38')
    work.pop('_bound_picking_spacing', None)
    stabilize_instrumental_rhythm_v2(work)
    guitar = work['arrangements']['guitar']
    if not legacy_right_hand:
        from default_guitar_realization import solve_default_fingers
        from guitar_finger_continuity import validate_finger_continuity
        from instrumental_techniques import (VERSION as technique_version, VERSION_V2,
                                             plan_instrumental_techniques, plan_instrumental_techniques_v2)
        voice = work['accepted_vocal_project']
        solve_default_fingers(guitar, voice)
        evidence = report.get('replay', {}).get('evidence', {})
        if policy.uses_v311_plan(accompaniment_policy_version):
            from default_guitar_song_plan_v27 import fit_final_spacing, replay_final_spacing

            if evidence.get('technique_policy_version') != VERSION_V2:
                raise ValueError(f'协议 {policy.performance_protocol_for(accompaniment_policy_version)} 缺少技巧策略 2 的绑定')
            guitar['default_right_hand_plan']['technique_policy_version'] = VERSION_V2
            plan_instrumental_techniques_v2(work)
            if bound_spacing is None:
                fit_final_spacing(work, evidence['accompaniment_v38'])
            else:
                replay_final_spacing(work, evidence['accompaniment_v38'], *bound_spacing)
            if policy.uses_v312_plan(accompaniment_policy_version):
                from default_guitar_song_plan_v28 import verify_comfort

                while solve_default_fingers(guitar, voice):
                    plan_instrumental_techniques_v2(work)
                verify_comfort(guitar, SongClock(voice))
        elif 'technique_policy_version' in evidence or (not evidence and bound_evidence is None):
            guitar['default_right_hand_plan']['technique_policy_version'] = technique_version
            if 'frozen_performance' in evidence:
                guitar['instrumental_techniques'] = deepcopy(evidence['frozen_performance']['techniques'])
            else:
                plan_instrumental_techniques(work)
        check = validate_finger_continuity(guitar, voice)
        if not check['valid']:
            raise ValueError(str(check['errors'][:4]))
    if any(k in guitar for k in ('default_pattern_actions', 'instrumental_techniques', 'default_right_hand_plan')):
        validate_effective_bindings(guitar)
    if shared_plan:
        work['shared_analysis'] = nominal
    if policy.uses_v312_plan(accompaniment_policy_version):
        from guitar_harmony_coverage import bind_coverage

        bind_coverage(work)
    work['harmony_v2']['source_digest'] = source_digest(work)
    if not legacy_right_hand and SOURCE in work:
        work[SOURCE]['source_digest'] = work['harmony_v2']['source_digest']
    if fresh_route:
        from guitar_performing_score import build
        from guitar_variable_repeat import build_repeat_plan, validate_repeat_plan
        form = build(work)
        if form:
            work['guitar_performance_edition'] = form
        if 'notation' in work['accepted_vocal_project']:
            route = build_repeat_plan(work)
            result = validate_repeat_plan(route,work)
            if not result['valid']:
                raise ValueError('跨界拆分后反复路线校验失败 '+str(result['errors'][:3]))
    project.clear()
    project.update(work)
    return (strum_evidence,vocal_strum_evidence) if transcribed else vocal_strum_evidence


def stabilize_instrumental_rhythm_v2(project) -> dict:
    """Publish note changes, derived duration events and their audit as one transaction."""
    if project.get('right_hand_selection'):
        # This editor format verifies one whole-song hash against the selected
        # parent. Even notes outside selected intervals are part of that binding.
        report = {'version':VERSION,'selected':True,'sections':[]}
        project[SOURCE] = report
        return report
    old = project.get(SOURCE)
    final = project.get('instrumental_arrangement_v2')
    if final and 'rest_intervals' in final:
        # The four-layer planner has already quantized and physically placed each
        # group. A second independent snap could split a strum or fill a breath.
        from harmony_v2_guitar import _digest
        binding = _digest(final)
        digest = source_digest(project)
        if (old and old.get('version') == VERSION and old.get('source_digest') == digest
                and old.get('arrangement_digest') == binding):
            return old
        _verify_final_attacks(project, final)
        sections = (final['replay']['evidence']['accompaniment_v38']['plan']['effective_sections']
                    if final.get('pure_strum_policy_version')==4 else project['shared_analysis']['sections'])
        report = dict(version=VERSION, sections=[dict(s) for s in sections if s['kind'] in KINDS], changes={},
                      source_digest=digest, arrangement_digest=binding,
                      gate_digest=final['gate_digest'])
        project[SOURCE] = report
        return report
    if (old and 'arrangement_digest' not in old and old.get('version') == VERSION
            and old.get('source_digest') == source_digest(project)):
        return old
    score = _Score(project)
    playing = _Playing(score)
    leads, beds = set(),set()
    for ident,n in score.copy_notes.items():
        if score.domain(ident) is not None and (_melody(n) or _bed(n)):
            (leads if _melody(n) else beds).add(ident)
        else:
            playing.insert(n)
    _place_leads(score,playing,leads)
    _place_bed(score,playing,beds)
    # Python's stable sort keeps the original per-string order at unaffected attacks.
    notes = [playing.live[i] for i in score.original if i in playing.live]
    guitar = dict(score.guitar,notes=sorted(notes,key=lambda n:n['start_tick']))
    _update_events(score,guitar,leads|beds)
    work = dict(project, arrangements=dict(project['arrangements'],guitar=guitar))
    _refresh_guides(work)
    digest = source_digest(work)
    report = dict(version=VERSION, sections=list(score.profiles.values()), changes=dict(score.changes),
                  source_digest=digest)
    if 'source_digest' in project.get('harmony_v2',{}):
        project['harmony_v2']['source_digest'] = digest
    project['arrangements']['guitar'] = guitar
    project[SOURCE] = report
    return report
