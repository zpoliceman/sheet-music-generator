"""Decode basic sounding chords on the unfolded, listening-reviewed score."""
from bisect import bisect_right
from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import lru_cache
from time import perf_counter

import numpy as np

from guitar_complete_grip_motion import locked_note_ids
from guitar_variable_repeat import measure_timeline, recovery_grid
from harmony_v2_color import refine_harmony_colors_and_bass
from harmony_v2_coupling import coupling_bonuses, find_melodic_repeats, find_repeat_sections
from harmony_v2_theory import (
    POP_PROGRESSIONS, ROOTS, QUALITIES, acoustic_evidence, infer_harmonic_key_segments,
    key_model, main_vocal_note,
)
from listening_meter_projection import project_score
from listening_score_decisions import apply_decisions


QUARTER = 480
N_STATES = len(ROOTS)
_COLUMNS = np.arange(N_STATES)
_DIFFERENT = ~np.eye(N_STATES, dtype=bool)
_FINAL_TRIADS = np.tile([q in ('', 'm') for q in QUALITIES], 12)


def _project_and_bars(project, repeat_plan=None):
    """Return the same coordinate system for bars, audio windows and melody notes."""
    vocal = project['accepted_vocal_project']
    revision = project.get('bar_boundary_revision') or {}
    timeline = revision.get('measure_timeline') or vocal.get('timing', {}).get('measure_timeline')
    recovered = (repeat_plan or {}).get('actual_measure_timeline')
    # The listening tools can retime notes and acoustic windows as well as bar lines.
    # A recording id binds their decisions; a standalone analysis fixture has none.
    view = project
    if vocal.get('inputs', {}).get('mix_audio_sha256'):
        view = deepcopy(project)
        project_score(view)
        apply_decisions(view)
    projected = view['accepted_vocal_project'].get('timing', {})
    # Old repeat plans may still contain bars merged or removed at review.
    incomplete = not timeline or (not projected.get('listening_projection') and (
        len(timeline) < vocal.get('statistics', {}).get('measure_count', 0) or
        any(left['end_tick'] != right['start_tick'] for left, right in zip(timeline, timeline[1:]))
    ))
    prefix_grid = recovery_grid(view, repeat_plan) if (repeat_plan or {}).get('recover_instrumental_prefix') else None
    if prefix_grid:
        rows = prefix_grid
    elif recovered and incomplete:
        rows = recovered
    else:
        rows = measure_timeline(view)
    bars = []
    for index, row in enumerate(rows, 1):
        start, end = int(row['start_tick']), int(row['end_tick'])
        if end <= start or (bars and start != bars[-1]['end_tick']):
            raise ValueError(f'Non-contiguous or empty measure {index}: {start}..{end}')
        meter = row['meter']
        label = meter if isinstance(meter, str) else f'{meter[0]}/{meter[1]}'
        bars.append(dict(row, play_measure=index, meter=label, start_tick=start,
                         end_tick=end, pickup=bool(row.get('pickup'))))
    return view, bars


def resolve_bars(project, repeat_plan=None):
    """Return private bar records in performance order, including partial measures."""
    return _project_and_bars(project, repeat_plan)[1]


def legal_templates(bar):
    """Each tuple partitions the exact duration; offsets use 480 ticks per quarter."""
    duration = bar['end_tick'] - bar['start_tick']
    whole = (0, duration)
    if bar.get('pickup'):
        return (whole,)
    meter = bar['meter']
    n, d = map(int, meter.split('/') if isinstance(meter, str) else meter)
    beat = 1920 // d
    if (n, d, duration) == (4, 4, 1920):
        return (whole, (0, 960, duration), (0, 1440, duration),
                (0, 480, 960, duration))
    if duration == n * beat:
        middle = {(3, 4): 960, (6, 8): 720, (4, 8): 480, (2, 4): 480}.get((n, d))
    else:
        middle = None
    if middle is None:
        # Expressive holds/partial bars may be much longer or shorter than n beats.
        # Keep both sides of the cut at least one full metrical pulse long.
        pulse = 3 * beat if n >= 6 and n % 3 == 0 and d == 8 else beat
        middle = (duration // (2 * pulse)) * pulse
    return (whole, (0, middle, duration)) if 0 < middle < duration else (whole,)


def _integral(starts, ends, rates, points):
    """Integrate constant rates over [start,end), including gaps and overlapping notes."""
    rates = np.asarray(rates, dtype=float)
    points = np.asarray(points, dtype=float)
    scalar = rates.ndim == 1
    if scalar:
        rates = rates[:, None]
    starts = np.asarray(starts)
    ends = np.asarray(ends)
    if len(starts) and np.all(starts[1:] >= ends[:-1]):
        # Piecewise integration at the original boundaries keeps the cumulative
        # acoustic score *identical* at both ends of every silent interval.
        spans = ends - starts
        zero = np.zeros((1, rates.shape[1]))
        prefix = np.vstack((zero, np.cumsum(rates * spans[:, None] / QUARTER, axis=0)))
        active = np.searchsorted(starts, points, side='right') - 1
        rows = np.maximum(active, 0)
        elapsed = np.clip(points - starts[rows], 0., spans[rows])
        totals = prefix[rows] + elapsed[:, None] * rates[rows] / QUARTER
        # Use the same cumulative value on both sides of an exact end or gap.
        after = (active >= 0) & (points >= ends[rows])
        totals[after] = prefix[rows[after] + 1]
        return totals[:, 0] if scalar else totals
    totals = np.zeros((len(points), rates.shape[1]))
    for ticks, sign in ((starts, 1), (ends, -1)):
        ticks = np.asarray(ticks)
        order = np.argsort(ticks, kind='stable')
        ordered = ticks[order]
        rows = rates[order]
        zero = np.zeros((1, rates.shape[1]))
        slope = np.vstack((zero, np.cumsum(rows, axis=0)))
        moment = np.vstack((zero, np.cumsum(rows * ordered[:, None], axis=0)))
        indices = np.searchsorted(ordered, points, side='right')
        totals += sign * (points[:, None] * slope[indices] - moment[indices])
    totals /= QUARTER
    return totals[:, 0] if scalar else totals


def _pitched(notes):
    return [n for n in notes if n.get('pitch_midi') is not None and
            n['end_tick'] > n['start_tick'] and not (n.get('grace') or
            n.get('collapsed_to_grace') or n.get('role') in ('ornament', 'grace'))]


def _boundaries(view, bars, evidence, vocal, guitar):
    starts = [b['start_tick'] for b in bars]
    ends = [b['end_tick'] for b in bars]
    # Active audio windows can straddle a revised bar line.
    populated = _integral(evidence.start_ticks, evidence.end_ticks,
                          evidence.active.astype(float), starts + ends[-1:])
    audible = np.flatnonzero(np.diff(populated) > 1e-7)
    first_audio = int(audible[0]) if audible.size else None
    last_audio = int(audible[-1]) if audible.size else None
    sounding_notes = [n for n in guitar if n.get('end_tick', 0) > n.get('start_tick', 0)
                      and n['end_tick'] > starts[0] and n['start_tick'] < ends[-1]]
    first_note = last_note = None
    if sounding_notes:
        first_note = max(0, bisect_right(starts, min(n['start_tick'] for n in sounding_notes)) - 1)
        last_note = bisect_right(starts, max(n['end_tick'] for n in sounding_notes) - 1) - 1
    # Printed/inferred chord labels never count as evidence of a sounding bar.
    first = first_audio if first_audio is not None else first_note
    stops = [idx for idx in (last_audio, last_note) if idx is not None]
    last = max(stops) if stops else None
    sections = view.get('shared_analysis', {}).get('sections', [])
    ending = set()
    if first is not None:
        for section in sections:
            if section.get('start_tick', 0) < ends[last] and section.get('end_tick', 0) > starts[first]:
                ending.add(min(last, bisect_right(starts, section['end_tick'] - 1) - 1))

    entry = None
    if vocal:
        labeled = [n for n in vocal if n.get('lyric_index') is not None]
        anchors = labeled or vocal
        initial = min(n['start_tick'] for n in anchors)
        i = max(0, bisect_right(starts, initial) - 1)
        beat = QUARTER * 4 // int(bars[i]['meter'].split('/')[1])
        # A syllable borrowed from the next phrase at the very end of an intro
        # does not claim the downbeat of the preceding bar.
        entry_notes = [n for n in anchors if initial <= n['start_tick'] < ends[i]]
        syllables = {n['lyric_index'] if labeled else n['start_tick'] for n in entry_notes}
        covered = sum(min(n['end_tick'], ends[i]) - n['start_tick'] for n in entry_notes)
        duration = ends[i] - starts[i]
        sustained_phrase = (initial - starts[i] <= duration / 2 and
                            len(syllables) >= 2 and covered >= .40 * duration)
        if bars[i]['pickup'] or (initial >= starts[i] + beat and not sustained_phrase):
            i += 1
        for j in range(i, len(bars)):
            if not bars[j]['pickup'] and any(n['start_tick'] < ends[j] and
                                              n['end_tick'] > starts[j] for n in vocal):
                entry = j
                break

    def number(i):
        return bars[i]['play_measure'] if i is not None else None

    return dict(first_sounding_measure=number(first), first_full_vocal_measure=number(entry),
                last_sounding_measure=number(last), section_end_measures=[number(i) for i in sorted(ending)])


@lru_cache(maxsize=1)
def _melodic_fit():
    table = np.zeros((12, N_STATES))
    for j, state in enumerate(key_model(0, 'major').states):
        chord = {'': (0, 4, 7), 'm': (0, 3, 7), 'sus4': (0, 5, 7),
                 'm7b5': (0, 3, 6, 10)}[state.quality]
        for pitch in range(12):
            interval = (pitch - state.root_pc) % 12
            if interval in chord:
                fit = .47
            elif interval in (2, 10, 11):
                fit = .04
            elif any((interval - tone) % 12 in (1, 11) for tone in chord):
                fit = -.70
            else:
                fit = -.20
            table[pitch, j] = fit
    return table


def _melodic_integral(view, bars, vocal, guitar, points):
    starts = [b['start_tick'] for b in bars]
    sung = [(n, 1.) for n in vocal]
    vocal_start = np.asarray([n['start_tick'] for n in vocal])
    vocal_end = np.asarray([n['end_tick'] for n in vocal])
    arrangement = view.get('arrangements', {}).get('guitar', {})
    locked = locked_note_ids(arrangement) | set(arrangement.get('locked_note_ids', []))
    for note in _pitched(guitar):
        if note.get('role') not in ('instrumental_melody', 'countermelody') and note.get('id') not in locked:
            continue
        if not np.any((vocal_start < note['end_tick']) & (vocal_end > note['start_tick'])):
            sung.append((note, .52))
    start, end, rates = [], [], []
    fit = _melodic_fit()
    for note, voice in sung:
        a, b = note['start_tick'], note['end_tick']
        bar = bars[max(0, bisect_right(starts, a) - 1)]
        beat = 1920 // int(bar['meter'].split('/')[1])
        if bar['meter'] == '6/8':
            beat *= 3
        offset = a - bar['start_tick']
        strength = .32 + .42 * min(1., (b - a) / beat)
        if offset == 0:
            strength += .35
        elif offset % beat == 0:
            strength += .18
        start.append(a)
        end.append(b)
        rates.append(voice * strength * fit[int(note['pitch_midi']) % 12])
    return _integral(start, end, np.asarray(rates).reshape(-1, N_STATES), points)


@dataclass
class _Slot:
    at: int
    end: int
    tonic_pc: int
    mode: str
    audio: np.ndarray
    theory: np.ndarray
    melody: np.ndarray
    context: np.ndarray
    boundary: np.ndarray
    confidence: float
    bass_pc: object
    cadence: float
    ending_tonic: np.ndarray
    audio_unweighted: np.ndarray
    coupling: np.ndarray
    ends_song: bool
    rhythm_bonus: float = 0.

    def emission(self):
        return (self.audio + self.theory + self.melody + self.context + self.boundary
                + self.coupling + self.rhythm_bonus)

    def state(self, model, index):
        state = model.states[index]
        # The parallel major triad on the last minor-key tonic is a Picardy
        # ending. Inside the phrase the same triad can still lead to iv.
        if (self.ends_song and self.mode == 'minor' and
                state.root_pc == self.tonic_pc and state.quality == ''):
            return replace(state, degree='I', function='T', target=None)
        return state


@lru_cache(maxsize=24)
def _motifs(tonic, mode):
    # The same surface chord in two keys can have entirely different continuations.
    states = key_model(tonic, mode).states
    degrees = {s.degree: i for i, s in enumerate(states) if s.function != 'chromatic'}
    continuations = {}
    for path in POP_PROGRESSIONS:
        for a, b, c in zip(path, path[1:], path[2:]):
            if all(degree in degrees for degree in (a, b, c)):
                continuations.setdefault((degrees[a], degrees[b]), set()).add(degrees[c])
    return continuations


def _progression_integral(evidence, segments, points):
    """Look back four quarter notes for two distinct, acoustically supported chords.

    Example: observed IV then V supports iii in 4536251. This observation is
    shared by all competing rhythms; it cannot grow with the number of cuts.
    """
    segment_starts = [s['start_tick'] for s in segments]
    rates = np.zeros_like(evidence.scores)
    history = []
    previous_segment = None
    for i, (at, end, conf) in enumerate(zip(evidence.start_ticks, evidence.end_ticks,
                                             evidence.confidence)):
        segment = max(0, bisect_right(segment_starts, at) - 1)
        if segment != previous_segment or conf < .20 or (
                i and at > evidence.end_ticks[i-1]):
            history.clear()
        previous_segment = segment
        if conf < .20:
            continue
        key = segments[segment]
        tonic, mode = key['tonic_pc'], key['mode']
        history = [(stop, state) for stop, state in history if stop > at - 4 * QUARTER]
        if len(history) >= 2:
            pair = (history[-2][1], history[-1][1])
            for candidate in _motifs(tonic, mode).get(pair, ()):
                rates[i, candidate] = .16 * conf
        strength = evidence.scores[i] + .35 * key_model(tonic, mode).prior
        best_two = np.argpartition(strength, -2)[-2:]
        winner = best_two[strength[best_two].argmax()]
        if np.ptp(strength[best_two]) < .08:
            continue
        if history and history[-1][1] == winner:
            history.pop()
        history.append((end, winner))
    return _integral(evidence.start_ticks, evidence.end_ticks, rates, points)


@lru_cache(maxsize=24)
def _boundary_weights(tonic_pc, mode):
    model = key_model(tonic_pc, mode)
    tonic = np.array([s.function == 'T' and s.degree in ('I', 'i') for s in model.states])
    opening = np.array([1. if t else .40 if mode == 'major' and s.degree in ('IV', 'vi') else 0.
                        for t, s in zip(tonic, model.states)])
    ending = tonic.astype(float)
    if mode == 'minor':
        ending[tonic_pc * len(QUALITIES)] = .78
    return ending, opening


def _make_slots(bar, parts, tables, boundaries, segments, segment_starts):
    indices, c_audio, c_conf, c_bass, c_melody, c_context, c_raw, c_active = tables
    number = bar['play_measure']
    start, end = bar['start_tick'], bar['end_tick']
    opens = number in (boundaries['first_sounding_measure'], boundaries['first_full_vocal_measure'])
    ends_song = number == boundaries['last_sounding_measure']
    ends_section = number in boundaries['section_end_measures']
    slots = {}
    for a, b in sorted({pair for t in parts for pair in zip(t, t[1:])}):
        left, right = indices[start+a], indices[start+b]
        duration = (b - a) / QUARTER
        conf = float(np.clip((c_conf[right] - c_conf[left]) / duration, 0., 1.))
        bass = c_bass[right] - c_bass[left]
        bass_pc = int(bass.argmax()) if bass.sum() > 1e-6 else None
        first = max(0, bisect_right(segment_starts, start+a) - 1)
        last = max(first, bisect_right(segment_starts, start+b-1) - 1)
        on = segments[first]
        prior = np.zeros(N_STATES)
        boundary = np.zeros(N_STATES)
        cadence = 0.
        # A modulation never creates a new legal cut. One held chord can accrue
        # prior evidence in two keys, with its surface label taken at its onset.
        for j in range(first, last+1):
            section = segments[j]
            lo = max(start+a, section['start_tick'])
            hi = min(start+b, section['end_tick'])
            model = key_model(section['tonic_pc'], section['mode'])
            tonic, opening = _boundary_weights(section['tonic_pc'], section['mode'])
            local_conf = c_conf[indices[hi]] - c_conf[indices[lo]]
            seg_dur = (hi - lo) / QUARTER
            seg_conf = np.clip(local_conf / max(seg_dur, 1e-6), 0., 1.)
            local_prior = model.prior * (.55 + .35 * seg_dur) * (1. - .45 * seg_conf)
            if ends_song and hi == end and section['mode'] == 'minor':
                # The closing parallel major is a tonic, so its within-phrase
                # secondary-dominant cost does not apply to this segment.
                local_prior[section['tonic_pc'] * len(QUALITIES)] = 0.
            prior += local_prior
            if a == 0 and j == first and opens:
                boundary += (3.70 - 1.40 * conf) * opening
            elif lo == section['start_tick']:
                boundary += 1.1 * tonic
        if start + b == end:
            if ends_song:
                boundary += (4.5 - conf) * tonic
                # The final voicing is a root-position triad, even for an open ending on V.
                boundary[~_FINAL_TRIADS] = -np.inf
                cadence = .55
            elif ends_section:
                boundary += .40 * tonic
                cadence = .20
        active = c_active[right] - c_active[left]
        raw = (c_raw[right] - c_raw[left]) / active if active > 1e-8 else np.zeros(N_STATES)
        slots[a, b] = _Slot(a, b, on['tonic_pc'], on['mode'], c_audio[right] - c_audio[left], prior,
                            c_melody[right] - c_melody[left], c_context[right] - c_context[left],
                            boundary, conf, bass_pc, cadence, tonic, raw, np.zeros(N_STATES),
                            ends_song and start + b == end)
    return slots


def _edge(model, slot, previous, template):
    trans = model.transition.copy()
    # Keep same-state cost zero, including across a silent stretch. An affirmative
    # transition preference alone must not manufacture a cycle without evidence.
    if slot.cadence:
        cadential = np.array([s.degree in ('V', 'Vsus4', 'IV', 'iv') for s in model.states])
        trans += slot.cadence * cadential[:, None] * slot.ending_tonic
    if previous is None:
        trans[_DIFFERENT] -= .24
        return trans, 0.
    # A change has to explain a contrast between the windows on its two sides.
    # Positive values favor the ordered pair (previous chord, new chord).
    contrast = previous.audio_unweighted - slot.audio_unweighted
    penalty, threshold = .54, .03
    if template == (0, 480, 960, 1920) and slot.at == 480:
        penalty, threshold = .62, .06
    elif template == (0, 1440, 1920):
        penalty, threshold = 1.10, .16
    # A silent tail cannot supply evidence for a new final chord.
    if slot.ends_song and slot.confidence == 0.:
        trans.fill(-np.inf)
    trans[contrast[:, None] - contrast[None, :] < threshold] = -np.inf
    trans[~_DIFFERENT] = -np.inf
    return trans - penalty, penalty


@dataclass
class _Route:
    slots: list
    edges: list
    penalties: list
    parents: list


def _routes(slots, templates):
    routes = []
    for template in templates:
        route = _Route([], [], [], [])
        for a, b in zip(template, template[1:]):
            slot = slots[a, b]
            model = key_model(slot.tonic_pc, slot.mode)
            edge, penalty = _edge(model, slot, route.slots[-1] if route.slots else None, template)
            route.slots.append(slot)
            route.edges.append(edge)
            route.penalties.append(penalty)
        routes.append(route)
    return routes


def _forward(routes, initial):
    all_scores = []
    for route in routes:
        scores = initial
        route.parents.clear()
        for slot, edge in zip(route.slots, route.edges):
            if scores is None:
                incoming = 0.
                parents = np.full(N_STATES, -1)
            else:
                options = scores[:, None] + edge
                parents = options.argmax(axis=0)
                incoming = options[parents, _COLUMNS]
            scores = incoming + slot.emission()
            route.parents.append(parents)
        all_scores.append(scores)
    stacked = np.array(all_scores)
    best_route = stacked.argmax(axis=0)
    return stacked[best_route, _COLUMNS], best_route


def _trace(history, final_state):
    chosen = []
    state = final_state
    for measure, best_route, routes in reversed(history):
        route = routes[best_route[state]]
        for i in range(len(route.slots)-1, -1, -1):
            slot = route.slots[i]
            model = key_model(slot.tonic_pc, slot.mode)
            chosen.append((measure, model, slot, route.edges[i], route.penalties[i], state))
            state = route.parents[i][state]
    return list(reversed(chosen))


def _event(trace, index):
    _, model, slot, edge, penalty, selected = trace[index]
    previous = trace[index-1][-1] if index else None
    scores = slot.emission().copy()
    incoming = float(edge[previous, selected]) if previous is not None else 0.
    if previous is not None:
        scores += edge[previous]
    if index+1 < len(trace):
        _, _, _, next_edge, _, following = trace[index+1]
        scores += next_edge[:, following]
    scores[selected] = -np.inf
    alternative = int(scores.argmax())
    runner_up = None
    if np.isfinite(scores[alternative]):
        state = slot.state(model, alternative)
        runner_up = dict(root_pc=state.root_pc, quality=state.quality, degree=state.degree,
                         sounding_name=state.sounding_name,
                         conditioned_score=float(scores[alternative]))
    selected_state = slot.state(model, selected)
    components = dict(audio=float(slot.audio[selected]), theory=float(slot.theory[selected]),
                      melody=float(slot.melody[selected]), progression=float(slot.context[selected]),
                      boundary=float(slot.boundary[selected]),
                      coupling=float(slot.coupling[selected] + slot.rhythm_bonus),
                      transition=incoming+penalty, split=-penalty)
    return dict(at=slot.at, end_at=slot.end, root_pc=selected_state.root_pc,
                quality=selected_state.quality, bass_pc=selected_state.root_pc,
                observed_bass_pc=slot.bass_pc, harmonic_tonic_pc=slot.tonic_pc, harmonic_mode=slot.mode,
                sounding_name=selected_state.sounding_name, degree=selected_state.degree,
                function=selected_state.function, confidence=slot.confidence,
                score_breakdown=components, runner_up=runner_up)


def _phrase_paths(trace, first, stop, k):
    """Exact k-best chord paths on the winning rhythm, conditioned on its neighbors."""
    if k == 0:
        return []
    nstates = len(trace[first][1].states)
    columns = np.arange(nstates)
    prior = trace[first-1][-1] if first else None
    _, _, slot, edge, _, _ = trace[first]
    scores = np.full((nstates, k), -np.inf)
    scores[:, 0] = slot.emission() + (edge[prior] if prior is not None else 0.)
    parents = []
    for _, _, slot, edge, _, _ in trace[first+1:stop]:
        # Flatten (incoming chord, rank) and retain the best k for each new chord.
        incoming = (scores[:, :, None] + edge[:, None, :]).reshape(-1, nstates)
        best = np.argpartition(-incoming, k-1, axis=0)[:k]
        order = np.argsort(-incoming[best, columns], axis=0, kind='stable')
        best = np.take_along_axis(best, order, axis=0)
        scores = incoming[best, columns].T + slot.emission()[:, None]
        parents.append(best.T)
    if stop < len(trace):
        scores = scores + trace[stop][3][:, trace[stop][-1], None]
    ranked = np.argsort(-scores.ravel(), kind='stable')[:k]
    paths = []
    for code in ranked:
        value = float(scores.ravel()[code])
        if not np.isfinite(value):
            break
        states = [int(code // k)]
        for parent in reversed(parents):
            code = int(parent.ravel()[code])
            states.append(code // k)
        events = []
        for (measure, model, slot, _, _, _), j in zip(trace[first:stop], reversed(states)):
            state = slot.state(model, j)
            events.append(dict(play_measure=measure, at=slot.at, end_at=slot.end,
                               root_pc=state.root_pc, quality=state.quality, degree=state.degree))
        paths.append(dict(score=value, events=events))
    return paths


def _phrases(trace, boundaries, k):
    phrases = []
    begin = 0
    ends = set(boundaries['section_end_measures'])
    for i, (number, *_) in enumerate(trace):
        if i+1 < len(trace) and trace[i+1][0] == number:
            continue
        if i+1 == len(trace) or number in ends or number - trace[begin][0] >= 3:
            phrases.append(dict(start_measure=trace[begin][0], end_measure=number,
                                scope='fixed_winning_rhythm_and_neighbor_chords',
                                paths=_phrase_paths(trace, begin, i+1, k)))
            begin = i+1
    return phrases


def _decode(lattice, measures):
    history = []
    scores = None
    for number, routes in lattice.items():
        scores, best = _forward(routes, scores)
        history.append((number, best, routes))
        measures[number-1]['events'] = []
    trace = _trace(history, int(scores.argmax())) if history else []
    for i, (number, *_) in enumerate(trace):
        measures[number-1]['events'].append(_event(trace, i))
    return trace


def _signature(trace):
    return [(number, slot.at, slot.end, state) for number, _, slot, _, _, state in trace]


def _coupled_decode(trace, measures, peers, lattice, slots_by_measure, templates, segments):
    for iteration in (1, 2):
        previous = _signature(trace)
        chord, rhythm = coupling_bonuses(measures, peers, slots_by_measure, templates, segments)
        for number in peers:
            for route, template in zip(lattice[number], templates[number]):
                for i, (a, b) in enumerate(zip(template, template[1:])):
                    base = slots_by_measure[number][a, b]
                    # A rhythm earns its bonus once, on its first slot.
                    route.slots[i] = replace(
                        base, coupling=chord.get((number, a, b), base.coupling),
                        rhythm_bonus=rhythm.get((number, template), 0.) if i == 0 else 0.)
        trace = _decode(lattice, measures)
        if _signature(trace) == previous:
            break
    return trace, iteration


def _consensus_decode(trace, measures, consensus_groups, lattice, slots_by_measure, templates_by_measure):
    """Pool acoustic and melodic evidence across aligned returning vocal sections.

    Bars with strong independent acoustic evidence contradicting the pooled consensus
    remain free so genuine reharmonizations are never flattened.
    """
    if not consensus_groups:
        return trace
    updated = False
    for group in consensus_groups:
        starts, length = group['starts'], group['length']
        if len(starts) < 2 or length < 4:
            continue
        if any((s + off) not in slots_by_measure for s in starts for off in range(length)):
            continue
        pooled_routes = []
        for off in range(length):
            ms = [s + off for s in starts]
            common_tpls = [t for t in templates_by_measure[ms[0]]
                           if all(t in templates_by_measure[m] for m in ms[1:])]
            if not common_tpls:
                pooled_routes = []
                break
            pooled_slots = {}
            for a, b in sorted({pair for t in common_tpls for pair in zip(t, t[1:])}):
                members = [slots_by_measure[m][a, b] for m in ms]
                ref = members[0]
                n_v = float(len(members))
                pooled_slots[a, b] = _Slot(
                    at=a, end=b, tonic_pc=ref.tonic_pc, mode=ref.mode,
                    audio=sum(x.audio for x in members) / n_v,
                    theory=sum(x.theory for x in members) / n_v,
                    melody=sum(x.melody for x in members) / n_v,
                    context=sum(x.context for x in members) / n_v,
                    boundary=sum(x.boundary for x in members) / n_v,
                    confidence=float(sum(x.confidence for x in members) / n_v),
                    bass_pc=ref.bass_pc,
                    cadence=max(x.cadence for x in members),
                    ending_tonic=ref.ending_tonic,
                    audio_unweighted=sum(x.audio_unweighted for x in members) / n_v,
                    coupling=np.zeros(N_STATES),
                    ends_song=False,
                )
            pooled_routes.append(_routes(pooled_slots, common_tpls))
        if not pooled_routes:
            continue
        history = []
        scores = None
        for off, routes in enumerate(pooled_routes):
            scores, best = _forward(routes, scores)
            history.append((off + 1, best, routes))
        if not history or not np.isfinite(scores).any():
            continue
        cons_trace = _trace(history, int(scores.argmax()))
        by_off = defaultdict(list)
        for off1, _, slot, _, _, state in cons_trace:
            by_off[off1 - 1].append((slot.at, slot.end, state))
        for off in range(length):
            cons_events = by_off[off]
            cons_tpl = tuple([a for a, _, _ in cons_events] + [cons_events[-1][1]])
            cons_states = [st for _, _, st in cons_events]
            for s in starts:
                m = s + off
                bar = measures[m - 1]
                bar_dur = bar['end_tick'] - bar['start_tick']
                quarters = max(1., bar_dur / QUARTER)
                own_events = bar['events']
                if not own_events:
                    continue
                own_tpl = tuple([e['at'] for e in own_events] + [own_events[-1]['end_at']])
                own_states = [e['root_pc'] * len(QUALITIES) + QUALITIES.index(e['quality'])
                              for e in own_events]

                def local_am_score(tpl, sts):
                    total = 0.
                    for idx_slot, ((a, b), st) in enumerate(zip(zip(tpl, tpl[1:]), sts)):
                        sl = slots_by_measure[m][a, b]
                        total += float(sl.audio[st] + sl.melody[st])
                        if idx_slot > 0:
                            pen = .62 if (tpl == (0, 480, 960, 1920) and a == 480) else (
                                1.10 if tpl == (0, 1440, 1920) else .54)
                            total -= pen
                    return total

                if (local_am_score(own_tpl, own_states) - local_am_score(cons_tpl, cons_states)) / quarters >= 0.75 and bar['confidence'] >= 0.42:
                    continue
                tpl_idx = templates_by_measure[m].index(cons_tpl)
                # Clear stale pre-consensus peer coupling on this measure so consensus
                # does not fight outdated soft votes from Pass 1.
                for r_idx, other_route in enumerate(lattice[m]):
                    other_tpl = templates_by_measure[m][r_idx]
                    for j_sl, (a, b) in enumerate(zip(other_tpl, other_tpl[1:])):
                        other_route.slots[j_sl] = replace(
                            slots_by_measure[m][a, b],
                            coupling=np.zeros(N_STATES),
                            rhythm_bonus=0.,
                        )
                route = lattice[m][tpl_idx]
                for i_sl, ((a, b), st) in enumerate(zip(zip(cons_tpl, cons_tpl[1:]), cons_states)):
                    cur_sl = route.slots[i_sl]
                    bonus = np.zeros(N_STATES)
                    bonus[st] = 2.6 * (b - a) / bar_dur
                    rb = 2.2 if i_sl == 0 else 0.
                    route.slots[i_sl] = replace(cur_sl, coupling=bonus, rhythm_bonus=rb)
                    if i_sl > 0:
                        prev_st = cons_states[i_sl - 1]
                        if not np.isfinite(route.edges[i_sl][prev_st, st]):
                            model = key_model(cur_sl.tonic_pc, cur_sl.mode)
                            pen = route.penalties[i_sl]
                            edge_copy = route.edges[i_sl].copy()
                            edge_copy[prev_st, st] = float(model.transition[prev_st, st]) - pen
                            route.edges[i_sl] = edge_copy
                updated = True
    if updated:
        trace = _decode(lattice, measures)
    return trace


def plan_song_harmony_v2(project, *, repeat_plan=None, top_k=3, enable_coupling: bool = True,
                         enable_color: bool = True):
    """Decode sounding harmony on the projected timeline. Offsets are relative to each bar."""
    started = perf_counter()
    if not isinstance(top_k, int) or top_k < 0:
        raise ValueError('top_k must be a nonnegative integer')
    view, bars = _project_and_bars(project, repeat_plan)
    evidence = acoustic_evidence(view)
    segments = infer_harmonic_key_segments(view, bars, evidence=evidence)
    segment_starts = [s['start_tick'] for s in segments]
    vocal = [note for note in _pitched(view['accepted_vocal_project'].get('quantized_notes', []))
             if main_vocal_note(note)]
    guitar = view.get('arrangements', {}).get('guitar', {}).get('notes', [])
    boundaries = _boundaries(view, bars, evidence, vocal, guitar)
    templates = [legal_templates(bar) for bar in bars]
    points = sorted({bar['start_tick'] + at for bar, parts in zip(bars, templates)
                     for part in parts for at in part} | set(segment_starts))
    start, end = evidence.start_ticks, evidence.end_ticks
    confidence = evidence.confidence
    tables = (dict(zip(points, range(len(points)))),
              _integral(start, end, confidence[:, None] * evidence.scores, points),
              _integral(start, end, confidence, points),
              _integral(start, end, evidence.bass * evidence.active[:, None], points),
              _melodic_integral(view, bars, vocal, guitar, points),
              _progression_integral(evidence, segments, points),
              _integral(start, end, evidence.scores * evidence.active[:, None], points),
              _integral(start, end, evidence.active, points))
    measures = []
    lattice, slots_by_measure, templates_by_measure = {}, {}, {}
    for bar, parts in zip(bars, templates):
        number = bar['play_measure']
        segment = segments[max(0, bisect_right(segment_starts, bar['start_tick']) - 1)]
        record = {field: bar[field] for field in ('play_measure', 'start_tick', 'end_tick', 'meter', 'pickup')}
        record.update(harmonic_tonic_pc=segment['tonic_pc'], harmonic_mode=segment['mode'],
                      confidence=0., events=[])
        measures.append(record)
        if boundaries['first_sounding_measure'] is None or not (
                boundaries['first_sounding_measure'] <= number <= boundaries['last_sounding_measure']):
            continue
        slots = _make_slots(bar, parts, tables, boundaries, segments, segment_starts)
        record['confidence'] = slots[0, bar['end_tick'] - bar['start_tick']].confidence
        slots_by_measure[number] = slots
        templates_by_measure[number] = parts
        lattice[number] = _routes(slots, parts)
    trace = _decode(lattice, measures)
    peers, links, iterations = {}, [], 0
    section_links, consensus_groups = [], []
    if enable_coupling and trace:
        peers, links = find_melodic_repeats(measures, vocal, segments, boundaries)
        section_links, consensus_groups = find_repeat_sections(view, measures, evidence, boundaries)
        for sp in section_links:
            weight = 1.5 * sp['chroma_cosine']
            for off in range(sp['length']):
                u, v = sp['start_measure'] + off, sp['peer_start_measure'] + off
                for left, right in ((u, v), (v, u)):
                    nb = peers.setdefault(left, {})
                    nb[right] = max(nb.get(right, 0.), weight)
        if peers:
            trace, iterations = _coupled_decode(trace, measures, peers, lattice, slots_by_measure,
                                                templates_by_measure, segments)
        if consensus_groups:
            trace = _consensus_decode(trace, measures, consensus_groups, lattice,
                                      slots_by_measure, templates_by_measure)
    phrases = _phrases(trace, boundaries, top_k)
    if enable_color:
        opening_measures = {boundaries['first_sounding_measure'], boundaries['first_full_vocal_measure']}
        bar_starts = [bar['start_tick'] for bar in bars]
        for tick in segment_starts:
            bar_index = bisect_right(bar_starts, tick) - 1
            opening_measures.add(measures[bar_index]['play_measure'])
        refine_harmony_colors_and_bass(measures, evidence, vocal, boundaries['last_sounding_measure'],
                                       peers, opening_measures=opening_measures,
                                       consensus_groups=consensus_groups)
    if enable_coupling:
        version = 'harmony_v2_round2' if enable_color else 'harmony_v2_pass2'
    else:
        version = 'harmony_v2_pass1_color' if enable_color else 'harmony_v2_pass1'
    return dict(version=version, key_segments=segments, boundaries=boundaries,
                melodic_repeat_links=links, repeat_section_links=section_links,
                repeat_section_groups=consensus_groups, coupling_iterations=iterations,
                measures=measures, phrase_candidates=phrases,
                performance_speed_ms=round((perf_counter() - started) * 1000, 2))
