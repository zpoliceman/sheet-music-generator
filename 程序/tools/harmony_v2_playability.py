"""Try complete phrase realizations on private note copies before publishing a grip."""
from bisect import bisect_left, bisect_right
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
from itertools import combinations, groupby, permutations

from accompaniment_analysis import CHORD_TYPES
from accompaniment_arrange import TUNING
from approved_guitar_grips import approved
from guitar_capo import capo_at
from guitar_complete_grip_motion import locked_note_ids
from guitar_grip_library import fret_map
from guitar_pop_arrangement import locked
from harmony_v2_theory import QUALITIES, key_model
from listening_reviews import for_recording


def _key(row):
    return row['root_pc'], row['quality'], row['bass_pc']


def _target(span):
    return ((span['root_pc'] - span['capo']) % 12, span['quality'],
            (span['bass_pc'] - span['capo']) % 12)


def _functional_miss(target, row_key):
    """Treat same-root inversion/color simplifications as playable, not chord-rewriting misses."""
    r1, q1, _ = target
    r2, q2, _ = row_key
    if r1 != r2:
        return True
    if q1 == q2:
        return False
    major_family = {'', 'maj7', 'add9', 'sus2', '7'}
    minor_family = {'m', 'm7'}
    if q1 in major_family and q2 in major_family:
        return False
    if q1 in minor_family and q2 in minor_family:
        return False
    if q1 == 'sus4' and q2 in ('7sus4', ''):
        return False
    return True


def protected_indices(project):
    guitar = project['arrangements']['guitar']
    locks = locked_note_ids(guitar) | set(guitar.get('locked_note_ids', ()))
    reviewed = set(guitar.get('applied_picking_reviews', ()))
    intervals = []
    if reviewed:
        binding = project.get('shared_analysis', {}).get('input_binding', {})
        intervals = [(r['start_tick'], r['end_tick'])
                     for r in for_recording(binding).get('picking_reviews', ())
                     if r['key'] in reviewed]
    return {i for i, n in enumerate(guitar.get('notes', ()))
            if locked(n, locks) or n.get('selection_action_id') or n.get('reviewed_pluck_id')
            or any(a < n['end_tick'] and n['start_tick'] < b for a, b in intervals)}


class _Notes:
    """Hold original copies, attack groups and fixed-string occupancy across all phrases."""
    def __init__(self, project, spans):
        guitar = project['arrangements']['guitar']
        self.notes = deepcopy(guitar.get('notes', []))
        self.protected = protected_indices(project)
        fixed = defaultdict(list)
        pending = defaultdict(list)
        starts = [s['start_tick'] for s in spans]
        for i, note in enumerate(self.notes):
            tick = note['start_tick']
            j = bisect_right(starts, tick) - 1
            if i in self.protected or j < 0 or tick >= spans[j]['end_tick']:
                fixed[note['string']].append((tick, note['end_tick'], note['pitch_midi']))
            else:
                pending[tick].append(i)
        self.fixed = {s: sorted(fixed[s]) for s in TUNING}
        self.fixed_starts = {s: [row[0] for row in rows] for s, rows in self.fixed.items()}
        self.ticks = sorted(pending)
        self.attacks = pending

    def next_fixed(self, string, tick):
        starts = self.fixed_starts[string]
        j = bisect_right(starts, tick)
        if j and self.fixed[string][j-1][1] > tick:
            return tick
        return starts[j] if j < len(starts) else float('inf')

    def times(self, span):
        return self.ticks[bisect_left(self.ticks, span['start_tick']):
                          bisect_left(self.ticks, span['end_tick'])]

    def fixed_tones(self, tick):
        tones = set()
        for s, rows in self.fixed.items():
            j = bisect_right(self.fixed_starts[s], tick) - 1
            if j >= 0 and rows[j][1] > tick:
                tones.add(rows[j][2] % 12)
        return tones


@dataclass
class _Trial:
    # Note dictionaries are replaced, never edited in place. A rejected path thus
    # cannot even shorten a note carried over from a previously accepted phrase.
    changes: dict = field(default_factory=dict)
    ringing: dict = field(default_factory=dict)
    seen: dict = field(default_factory=dict)
    previous: dict = field(default_factory=dict)
    adjustments: list = field(default_factory=list)

    def fork(self):
        return _Trial(self.changes.copy(), self.ringing.copy(), self.seen.copy(),
                      self.previous, self.adjustments.copy())


def _choices(span, candidates, played, trial):
    primary = list(candidates(span, span['capo']))
    if not primary:
        raise RuntimeError(f"个人指法库没有可保持和声功能的按法 {_target(span)}")
    keys = list(dict.fromkeys(map(_key, primary)))
    groups = approved()
    root, quality, bass = keys[0]
    # A sibling inversion can provide an extra playable string at a dense attack.
    siblings = [k for k in groups if k[:2] == (root, quality) and k not in keys]
    by_key = defaultdict(list)
    for row in primary:
        by_key[_key(row)].append(row)
    for key in siblings:
        by_key[key] = list(groups[key].values())

    def effort(row):
        hand = fret_map(row)
        prior = trial.previous
        missing = sum(n['string'] not in hand for n in played)
        motion = sum(abs(n['fret'] - hand[n['string']]) for n in played if n['string'] in hand)
        shift = sum(abs(hand[s] - prior[s]) for s in hand.keys() & prior.keys())
        remembered = trial.seen.get(_key(row))
        return (remembered is not None and remembered != row['frets_6_to_1'],
                missing, motion + shift, row['priority'], max(hand.values()), row['id'])

    return [row for key in keys + siblings for row in sorted(by_key[key], key=effort)]


def _best_attack(notes, group, tick, capo, row, trial):
    """Minimize losses, cuts, bass errors and movement in that order."""
    hand = fret_map(row)
    pitch = {s: TUNING[s] + capo + fret for s, fret in hand.items()}
    release = {s: notes.next_fixed(s, tick) for s in hand}
    held = {s: i for s, i in trial.ringing.items() if trial.changes[i]['end_tick'] > tick}
    allowed = tuple(s for s in hand if release[s] > tick)
    group_notes = notes.notes
    fixed_tones = notes.fixed_tones(tick)
    bass = (row['bass_pc'] + capo) % 12
    root = (row['root_pc'] + capo) % 12
    core = {(interval + root) % 12 for interval in CHORD_TYPES[row['quality']][:3]} | {bass}
    maximum = min(len(allowed), len(group))
    minimum = sum(group_notes[i]['role'] == 'bass' for i in group)
    for count in range(maximum, minimum - 1, -1):
        best_cost = None
        best = None
        for keep in combinations(group, count):
            dropped = [i for i in group if i not in keep]
            if any(group_notes[i]['role'] == 'bass' for i in dropped):
                continue
            for strings in permutations(allowed, count):
                pairs = list(zip(keep, strings))
                cuts = sum(s in held for s in strings)
                cuts += sum(group_notes[i]['end_tick'] > release[s] for i, s in pairs)
                realized = ({pitch[s] % 12 for s in strings} | fixed_tones |
                            {trial.changes[i]['pitch_midi'] % 12 for s, i in held.items() if s not in strings})
                original = {group_notes[i]['pitch_midi'] % 12 for i in keep}
                # When the old harmony changes, even an old non-chord pitch may
                # double a kept tone once projected onto the new voicing.
                for i in dropped:
                    n = group_notes[i]
                    nearest = min(hand, key=lambda s: abs(pitch[s] - n['pitch_midi']))
                    if n['pitch_midi'] % 12 not in original | realized and pitch[nearest] % 12 not in realized:
                        break
                else:
                    missed_bass = sum(group_notes[i]['role'] == 'bass' and pitch[s] % 12 != bass
                                      for i, s in pairs)
                    movement = sum(10 * abs(s - group_notes[i]['string']) +
                                   abs(pitch[s] - group_notes[i]['pitch_midi']) for i, s in pairs)
                    lost_tones = len(core - realized) if dropped else 0
                    nonduplicates = sum(group_notes[i]['pitch_midi'] % 12 not in original for i in dropped)
                    cost = (cuts, missed_bass, lost_tones, nonduplicates, movement)
                    if best_cost is None or cost < best_cost:
                        best_cost, best = cost, (pairs, dropped)
        if best is not None:
            return best, held, release
    return None


def _remap_copy(notes, span, row, times, base):
    trial = base.fork()
    capo = span['capo']
    hand = fret_map(row)
    for tick in times:
        result = _best_attack(notes, notes.attacks[tick], tick, capo, row, trial)
        if result is None:
            return None
        (pairs, dropped), held, release = result
        for i in dropped:
            n = notes.notes[i]
            trial.adjustments.append(dict(kind='drop_redundant_harmony', tick=tick, note_id=n.get('id'),
                                          original=dict(n), grip_id=row['id']))
            trial.changes[i] = None
        for i, s in pairs:
            if s in held:
                j = held[s]
                before = trial.changes[j]
                trial.changes[j] = dict(before, end_tick=tick)
                trial.adjustments.append(dict(kind='trim_sustain', tick=tick, note_id=before.get('id'),
                                              string=s, old_end_tick=before['end_tick'], end_tick=tick))
            n = notes.notes[i]
            end = min(n['end_tick'], release[s])
            if end < n['end_tick']:
                trial.adjustments.append(dict(kind='trim_sustain', tick=end, note_id=n.get('id'),
                                              string=s, old_end_tick=n['end_tick'], end_tick=end))
            after = dict(n, string=s, fret=hand[s], pitch_midi=TUNING[s] + capo + hand[s], end_tick=end)
            if 'finger' in after:
                after['finger'] = row['建议手指_按弦号'].get(str(s), 0)
            trial.changes[i] = after
            trial.ringing[s] = i
    trial.previous = hand
    trial.seen[_key(row)] = row['frets_6_to_1']
    return trial


def _strict_phrase(spans, candidates, notes, base):
    """Search across attacks and grip changes. Equal future string releases share one search state."""
    times = [notes.times(span) for span in spans]
    played = [[notes.notes[i] for tick in ticks for i in notes.attacks[tick]] for ticks in times]
    failed = set()

    def at_span(j, before):
        if j == len(spans):
            return [], before, 0
        span = spans[j]
        start = span['start_tick']
        # Distinct histories (including entirely silent spans) may have exactly
        # the same occupied strings. Grip preferences only affect search order.
        state = j, tuple(max(start, before.changes[before.ringing[s]]['end_tick'])
                         if s in before.ringing else start for s in range(1, 7))
        if state in failed:
            return None
        rows = _choices(span, candidates, played[j], before)
        absent = _target(span) != _key(rows[0])
        for row in rows:
            hand = fret_map(row)
            pitch = {s: TUNING[s] + span['capo'] + f for s, f in hand.items()}
            bass = (row['bass_pc'] + span['capo']) % 12

            def attack(k, trial):
                if k == len(times[j]):
                    after = trial.fork()
                    after.previous = hand
                    after.seen[_key(row)] = row['frets_6_to_1']
                    if absent or row['id'] != rows[0]['id']:
                        after.adjustments.append(dict(kind='missing_grip' if absent else 'alternate_grip',
                                                      tick=span['start_tick'], target=list(_target(span)),
                                                      first_grip=rows[0]['id'], grip_id=row['id']))
                    return at_span(j + 1, after)
                tick = times[j][k]
                releases = tuple(max(tick, trial.changes[trial.ringing[s]]['end_tick'])
                                 if s in trial.ringing else tick for s in range(1, 7))
                token = j, k, row['id'], releases
                if token in failed:
                    return None
                group = notes.attacks[tick]
                free = {s: notes.next_fixed(s, tick) for s in hand if releases[s-1] == tick}
                best = {}
                next_idx = bisect_right(notes.ticks, tick)
                following = notes.ticks[next_idx] if next_idx < len(notes.ticks) else float('inf')
                for strings in permutations(free, len(group)):
                    future = list(releases)
                    miss = distance = 0
                    for i, s in zip(group, strings):
                        n = notes.notes[i]
                        if free[s] < n['end_tick']:
                            break
                        future[s-1] = n['end_tick']
                        miss += n['role'] == 'bass' and pitch[s] % 12 != bass
                        distance += 10 * abs(s - n['string']) + abs(pitch[s] - n['pitch_midi'])
                    else:
                        effect = tuple(max(following, end) for end in future)
                        option = miss, distance, strings
                        if effect not in best or option < best[effect]:
                            best[effect] = option
                for _, _, strings in sorted(best.values()):
                    step = trial.fork()
                    for i, s in zip(group, strings):
                        n = dict(notes.notes[i], string=s, fret=hand[s], pitch_midi=pitch[s])
                        if 'finger' in n:
                            n['finger'] = row['建议手指_按弦号'].get(str(s), 0)
                        step.changes[i] = n
                        step.ringing[s] = i
                    result = attack(k + 1, step)
                    if result is not None:
                        return result
                failed.add(token)
                return None

            result = attack(0, before)
            if result is not None:
                tail, after, misses = result
                severe = int(_functional_miss(_target(span), _key(row)))
                return [dict(span, row=row), *tail], after, misses + severe
        failed.add(state)
        return None

    return at_span(0, base)


def _safe_phrase(spans, candidates, notes, base):
    trial = base
    decided = []
    missing = 0
    for span in spans:
        times = notes.times(span)
        played = [notes.notes[i] for tick in times for i in notes.attacks[tick]]
        rows = _choices(span, candidates, played, trial)
        absent = _target(span) != _key(rows[0])
        choice = None
        best_cost = None
        for row in rows:
            attempt = _remap_copy(notes, span, row, times, trial)
            if attempt is not None:
                edits = attempt.adjustments[len(trial.adjustments):]
                cost = (sum(e['kind'] == 'drop_redundant_harmony' for e in edits), len(edits))
                if best_cost is None or cost < best_cost:
                    best_cost, choice = cost, (row, attempt)
                if not edits:
                    break
        if choice is None:
            return None
        row, trial = choice
        if absent or row['id'] != rows[0]['id']:
            trial.adjustments.append(dict(kind='missing_grip' if absent else 'alternate_grip',
                                          tick=span['start_tick'], target=list(_target(span)),
                                          first_grip=rows[0]['id'], grip_id=row['id']))
        missing += int(absent)
        decided.append(dict(span, row=row))
    return decided, trial, missing


def _spans(project, measures):
    guitar = project['arrangements']['guitar']
    boundaries = [s['start_tick'] for s in guitar.get('configuration', guitar).get('capo_segments', ())]
    spans = []
    for i, bar in enumerate(measures):
        start = bar['start_tick']
        for event in bar['events']:
            left, right = start + event['at'], start + event['end_at']
            cuts = [left, *(t for t in boundaries if left < t < right), right]
            for a, b in zip(cuts, cuts[1:]):
                spans.append(dict(event, at=a-start, end_at=b-start, start_tick=a, end_tick=b,
                                  bar=i, capo=capo_at(guitar, a)))
    return spans


def _alternative(spans, paths, rank):
    # The planner ranks basic paths before color refinement and capo splitting.
    # Keep both refinements for unchanged slots and change only the decoded differences.
    base_events = {(e['play_measure'], e['at']): e for e in paths[0]['events']}
    alternatives = paths[rank]['events']
    result = []
    for span in spans:
        bar = span['bar'] + 1
        alt = next(e for e in alternatives if e['play_measure'] == bar and e['at'] <= span['at'] < e['end_at'])
        base = base_events[bar, alt['at']]
        fields = ('root_pc', 'quality', 'degree')
        if all(alt.get(k) == base.get(k) for k in fields):
            result.append(span)
            continue
        root, quality = alt['root_pc'], alt['quality']
        function = alt.get('function')
        if function is None:
            if alt['degree'] == 'I':
                function = 'T'
            else:
                states = key_model(span.get('harmonic_tonic_pc', 0), span.get('harmonic_mode', 'major')).states
                function = states[root * len(QUALITIES) + QUALITIES.index(quality)].function
        result.append(dict(span, root_pc=root, quality=quality, bass_pc=alt.get('bass_pc', root),
                           degree=alt['degree'], function=function))
    return result


def _verify(notes, trial, guitar):
    output = []
    for index, original in enumerate(notes.notes):
        note = trial.changes.get(index, original)
        if index in notes.protected and note != guitar['notes'][index]:
            raise AssertionError(f"锁定音符被改动 {original.get('id')}")
        if note is not None:
            output.append(note)
    ends = {}
    for n in sorted(output, key=lambda n: n['start_tick']):
        s, start = n['string'], n['start_tick']
        if (s not in TUNING or n['fret'] < 0 or n['end_tick'] <= start
                or n['pitch_midi'] != TUNING[s] + capo_at(guitar, start) + n['fret']
                or ends.get(s, start) > start):
            raise AssertionError(f"弦谱音高、时值或同弦延音冲突 {n.get('id')}，弦 {s}，位置 {start}")
        ends[s] = n['end_tick']
    return output


def _try_paths(phrase, paths, preceding, candidates, notes, trial, *, preserve_repeat=False):
    best = _strict_phrase(preceding + phrase, candidates, notes, trial)
    selected_rank = 0
    if best is not None and preserve_repeat:
        return best, selected_rank
    for rank, path in enumerate(paths[1:], 1):
        if (best is not None and best[2] == 0) or paths[0]['score'] - path['score'] > 1.5:
            break
        alternate = _alternative(phrase, paths, rank)
        attempt = _strict_phrase(preceding + alternate, candidates, notes, trial)
        if attempt is not None and (best is None or attempt[2] < best[2]):
            best, selected_rank = attempt, rank
    return best, selected_rank


def resolve_playability(project, plan, candidates):
    """Return resolved spans, verified notes and adjustments without mutating project."""
    spans = _spans(project, plan['measures'])
    notes = _Notes(project, spans)
    phrases = plan.get('phrase_candidates', ())
    memberships = {i - 1: j for j, p in enumerate(phrases)
                   for i in range(p['start_measure'], p['end_measure'] + 1)}
    repeat_bars = {s + off - 1 for g in plan.get('repeat_section_groups', ())
                   for s in g['starts'] for off in range(g['length'])}
    chosen = []
    trial = _Trial()
    previous_base = None
    previous_count = 0
    for owner, sequence in groupby(spans, key=lambda s: memberships.get(s['bar'], -s['bar'] - 1)):
        phrase = list(sequence)
        paths = phrases[owner]['paths'] if owner >= 0 else []
        start = phrase[0]['start_tick']
        in_repeat = any(sp['bar'] in repeat_bars for sp in phrase)
        best, selected_rank = _try_paths(phrase, paths, [], candidates, notes, trial,
                                         preserve_repeat=in_repeat)
        # A note from the preceding phrase may have another equally playable
        # string that leaves the new phrase its required bass or fixed solo string.
        # Reopen that phrase before shortening its sustain or omitting any attack.
        if ((best is None or selected_rank) and previous_base is not None
                and any(trial.changes[i]['end_tick'] > start for i in trial.ringing.values())):
            preceding = chosen[-previous_count:]
            retry_paths = paths if best is None else []
            retry, rank = _try_paths(phrase, retry_paths, preceding, candidates, notes, previous_base,
                                     preserve_repeat=in_repeat)
            if retry is not None and (best is None or retry[2] == 0):
                best, selected_rank = retry, rank
                preserved = [a for a in trial.adjustments[len(previous_base.adjustments):]
                             if a['kind'] == 'phrase_path']
                best[1].adjustments.extend(preserved)
                del chosen[-previous_count:]
        if best is None:
            best = _safe_phrase(phrase, candidates, notes, trial)
        if best is None:
            raise RuntimeError(f"保留锁定音符及低音时，没有可用的个人指法，起始小节 {phrase[0]['bar'] + 1}")
        # After a two-phrase replay the exact midpoint state is deliberately
        # discarded. The next phrase can still use all of the verified releases.
        previous_base = trial if len(best[0]) == len(phrase) else None
        previous_count = len(phrase)
        spans_used, trial, _ = best
        if selected_rank:
            trial.adjustments.append(dict(kind='phrase_path', tick=phrase[0]['start_tick'],
                                          rank=selected_rank + 1, score=paths[selected_rank]['score'],
                                          best_score=paths[0]['score']))
        chosen.extend(spans_used)
    return chosen, _verify(notes, trial, project['arrangements']['guitar']), trial.adjustments
