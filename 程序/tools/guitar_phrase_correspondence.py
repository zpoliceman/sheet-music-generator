"""Match independent guitar units by sounding harmony and local performance evidence."""
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations
from math import ceil
import re

import numpy as np

from accompaniment_observations_v311 import HIGH_MIDI, LOW_MIDI, SILENT_DB, SLICES
from accompaniment_observations_v38 import US
from accompaniment_plan_v310 import STYLE_US, onset_clusters
from accompaniment_policy import ordered_total
from guitar_rhythm_beams import beat_origin, beat_ticks


def _quality_class(quality):
    if 'sus' in quality:
        return 'sus'
    if quality.startswith(('dim', 'm7b5', 'ø', '°')):
        return 'diminished'
    if quality.startswith(('aug', '+')):
        return 'augmented'
    return 'minor' if quality.startswith('m') and not quality.startswith('maj') else 'major'


def _chord(row):
    if not row or row.get('name') in ('N.C.', 'N.C', 'NC'):
        return None
    root, bass, quality = row.get('root_pc'), row.get('bass_pc'), row.get('quality', '')
    if root is None and (identity := row.get('identity')):
        root, quality, bass = identity
    if root is None and (match := re.fullmatch(r'([A-G][b#♭♯]?)([^/]*)(?:/([A-G][b#♭♯]?))?',
                                                row.get('name', ''))):
        def pc(note):
            return ('C D EF G A B'.index(note[0]) + note[1:].count('#') + note[1:].count('♯')
                    - note[1:].count('b') - note[1:].count('♭')) % 12
        root, quality, bass = pc(match[1]), match[2], pc(match[3] or match[1])
    if not isinstance(root, int) or not 0 <= root < 12:
        return None
    bass = root if bass is None else bass
    if not isinstance(bass, int) or not 0 <= bass < 12:
        return None
    return dict(root_pc=root, bass_pc=bass, quality=quality, pitch_classes=row.get('pitch_classes', ()))


class Harmony:
    """Sounding harmony at a score tick, with the realized harmony first."""

    def __init__(self, shared, *, legacy=False):
        realized = [dict(e, start_tick=b['start_tick'] + e['at'], end_tick=b['start_tick'] + e['end_at'])
                    for b in (shared.get('harmony_v2') or {}).get('measures', ())
                    for e in b.get('events', ())]
        windows = [dict(r, chord=r.get('selected', r)) for r in shared.get('harmony_windows', ())]
        self.layers = []
        arranged = () if legacy else shared.get('arranged_harmony', ())
        for rows in (realized, arranged, windows, shared.get('harmony', ())):
            entries = []
            for row in sorted(rows, key=lambda r: r['start_tick']):
                source = row.get('chord', row) or {}
                chord = _chord(source)
                if chord is not None or source.get('name') in ('N.C.', 'N.C', 'NC'):
                    entries.append((row['start_tick'], row['end_tick'], chord))
            self.layers.append(([a for a, _, _ in entries], entries))

    def at(self, tick):
        for starts, rows in self.layers:
            i = bisect_right(starts, tick) - 1
            if i >= 0 and tick < rows[i][1]:
                return rows[i][2]

    def pitches(self, tick):
        chord = self.at(tick)
        if not chord:
            return ()
        from accompaniment_analysis import CHORD_TYPES

        root = chord['root_pc']
        pcs = chord['pitch_classes'] or [(root + p) % 12 for p in CHORD_TYPES.get(chord['quality'], (0,))]
        return {*pcs, root, chord['bass_pc']}

    def segments(self, a, z):
        cuts = {a, z}
        for _, layer in self.layers:
            cuts.update(t for x, y, _ in layer for t in (x, y) if a < t < z)
        points = sorted(cuts)
        segments = []
        for x, y in zip(points, points[1:]):
            chord = self.at(x)
            if chord:
                identity = (chord['root_pc'], chord['bass_pc'], _quality_class(chord['quality']))
            else:
                identity = (None, None, None)
            if segments and segments[-1][2:] == identity:
                segments[-1] = (segments[-1][0], y - a, *identity)
            else:
                segments.append((x - a, y - a, *identity))
        return segments


def clear_attack(row):
    return len(set(row['views'])) >= 3 and row['rise_db'] >= 6 and row['contrast_db'] >= 4.5


def _clip(value):
    return min(1., max(0., value))


def _local_slices(bar, a, z):
    start, length = bar['start_tick'], bar['end_tick'] - bar['start_tick']
    first = min(SLICES - 1, round(SLICES * (a - start) / length))
    return slice(first, max(first + 1, round(SLICES * (z - start) / length)))


def contour_slot(bar, tick):
    return min(SLICES - 1, max(0, (tick - bar['start_tick']) * SLICES // (bar['end_tick'] - bar['start_tick'])))


def contour_support(matrix, bar, tick, pitch=None):
    """Return local activity and, when in range, support for a specific pitch."""
    if matrix is None:
        return None
    slot = contour_slot(bar, tick)
    column = matrix[:, slot]
    peak = int(column.max())
    if peak <= SILENT_DB or peak < int(matrix.max()) - 37:
        return False
    if pitch is None or not LOW_MIDI <= pitch <= HIGH_MIDI:
        return None if pitch is not None else True
    return int(column[pitch - LOW_MIDI]) >= max(SILENT_DB, peak - 24)


def contour_attack_support(matrix, bar, tick, pitch):
    if not contour_support(matrix, bar, tick, pitch):
        return False
    slot = (tick - bar['start_tick']) * SLICES // (bar['end_tick'] - bar['start_tick'])
    index = pitch - LOW_MIDI
    level = int(matrix[index, slot])
    if slot == 0 or level - int(matrix[index, slot - 1]) >= 4:
        return True
    adjacent = [int(matrix[i, slot]) for i in (index - 2, index + 2) if 0 <= i < matrix.shape[0]]
    return level >= max(adjacent) + 4


def match_has_cycle(edges):
    """A target can supply a separate phrase only when the references stay acyclic."""
    incoming = defaultdict(set)
    for donor, target in edges:
        incoming[target].add(donor)
        incoming.setdefault(donor, set())
    ready = [span for span, parents in incoming.items() if not parents]
    while ready:
        parent = ready.pop()
        del incoming[parent]
        for span, parents in incoming.items():
            if parent in parents:
                parents.remove(parent)
                if not parents:
                    ready.append(span)
    return bool(incoming)


@dataclass
class Unit:
    index: int
    bar: dict
    start: int
    end: int
    level: str
    signature: tuple
    harmony: list
    guitar: list
    spectrum: object
    clarity: dict
    blocked: str | None

    @property
    def measure(self):
        return self.bar['number']


def _clarity(guitar, rows, route, measured, a, z, beat, *, strings_share=None, legacy=False):
    backing = route['guitar_backing']
    pad = backing['pad_share']
    masking = measured.get('masking_ratio') or 0.
    vocal, other = measured.get('vocal_rms_db'), measured.get('other_rms_db')
    vocal_mask = _clip((vocal - other + 5) / 22) if vocal is not None and other is not None else 0.
    string_share = (sum(r['family'] == 'strings_ensemble' for r in rows) / max(1, len(rows))
                    if strings_share is None else strings_share)
    count = max(1, len(guitar))
    multi = sum(len(set(r['views'])) >= 3 for r in guitar) / count
    rise = ordered_total(_clip(r['rise_db'] / 8) for r in guitar) / count
    contrast = ordered_total(_clip(r['contrast_db'] / 7) for r in guitar) / count
    span = min(1., len({(r['slot_tick'] - a) // beat for r in guitar}) / max(1, (z - a) / beat))
    onsets = len({c[0]['slot_tick'] for c in onset_clusters(guitar)})
    strong = len({c[0]['slot_tick'] for c in onset_clusters(r for r in guitar if clear_attack(r))})
    vocal_penalty = vocal_mask if legacy else .25 * vocal_mask
    score = (.23 * multi + .19 * rise + .17 * contrast + .18 * span
             + .23 * (1 - max(pad, vocal_penalty, string_share, .65 * masking)))
    natural_dynamics = multi >= .65 and strong >= ceil(.35 * onsets)
    sizes = [len({r['pitch'] for r in c}) for c in onset_clusters(guitar, STYLE_US)]
    arpeggio = sum(n == 1 for n in sizes) * 2 >= len(sizes)
    unmasked_dense = (not legacy and route['leader'] == 'guitar' and pad < .20 and string_share < .25
                      and route.get('style') != 'strum' and not route.get('confirmed_strum') and arpeggio
                      and masking < .45 and multi >= .48
                      and strong >= max(4 if z - a >= 4 * beat else 2, ceil(.25 * onsets)))
    clear = (score >= .65 and strong >= 2 and (strong >= .6 * onsets or natural_dynamics or unmasked_dense) and pad < .25
             and string_share < .35 and masking < (.50 if legacy else .65)
             and (not legacy or vocal_mask < .7))
    return dict(clarity_score=round(score, 4), clear=clear, onsets=onsets, clear_onsets=strong,
                pad_share=round(pad, 4), vocal_mask=round(vocal_mask, 4), strings_share=round(string_share, 4),
                other_rms_db=other, masking_ratio=measured.get('masking_ratio'), leader=route['leader'],
                multi_view_share=round(multi, 4), mean_rise_db=round(ordered_total(r['rise_db'] for r in guitar) / count, 3),
                mean_contrast_db=round(ordered_total(r['contrast_db'] for r in guitar) / count, 3), beat_span=round(span, 4))


def distinct_attacks(guitar):
    distinct = {}
    for r in sorted(guitar, key=lambda r: (clear_attack(r), len(set(r['views'])), r['rise_db'], -r['id'])):
        distinct[r['slot_tick'], r['pitch']] = r
    return sorted(distinct.values(), key=lambda r: (r['start_us'], r['pitch'], r['id']))


def unit_block(a, z, detail, windows, protection):
    blocked = next((r['reason'] for r in protection if r['start_tick'] < z and a < r['end_tick']), None)
    if blocked:
        return blocked
    if detail.get('other_rms_db') is not None and detail['other_rms_db'] <= SILENT_DB:
        return 'low_other_energy'
    active = [r['state'] for r in windows if r['start_tick'] < z and a < r['end_tick']]
    if 'active' not in active:
        return active[0] if active else 'outside_active_gate'


def unit_signature(bar, x, y, chord_spans):
    a, z = bar['start_tick'], bar['end_tick']
    meter, pickup = tuple(bar.get('meter', (4, 4))), bool(bar.get('pickup'))
    beat = beat_ticks(meter)
    origin = beat_origin(a, z, beat, pickup)
    shape = []
    for u, v, root, bass, _ in chord_spans:
        if shape and shape[-1][2:] == (root, bass):
            shape[-1] = (shape[-1][0], v, root, bass)
        else:
            shape.append((u, v, root, bass))
    return meter, pickup, z - a, x - a, y - x, (x - origin) % beat, tuple(shape)


def unit_spans(bar, harmony):
    a, z = bar['start_tick'], bar['end_tick']
    half = (a + z) // 2
    beat = beat_ticks(bar.get('meter', (4, 4)))
    chord_edges = [a] + [a + r[0] for l, r in zip(harmony, harmony[1:]) if l[2:4] != r[2:4]] + [z]
    spans = {(a, z): 'bar', (a, half): 'half', (half, z): 'half'}
    spans.update({(x, y): 'chord' for x, y in zip(chord_edges, chord_edges[1:])
                  if (x, y) not in spans and y - x >= beat})
    return {(x, y): level for (x, y), level in spans.items() if x < y}


def _make_units(bars, routes, halves, local, rows_by_bar, harmony, contours, metrics, windows, protection, *, legacy=False):
    half_routes = {(r['start_tick'], r['end_tick']): r for r in halves}
    units = []
    for i, (bar, route, guitar, rows) in enumerate(zip(bars, routes, local, rows_by_bar)):
        a, z = bar['start_tick'], bar['end_tick']
        half = (a + z) // 2
        beat = beat_ticks(bar.get('meter', (4, 4)))
        spans = unit_spans(bar, harmony.segments(a, z))
        measured = metrics.get(bar['number'], {})
        matrix = contours.get(bar['number'])
        for (x, y), level in sorted(spans.items()):
            detail = measured
            if measured and level != 'bar' and (y <= half or x >= half):
                detail = measured['halves'][int(x >= half)]
            blocked = unit_block(x, y, detail, windows, protection)
            chord_spans = harmony.segments(x, y)
            signature = unit_signature(bar, x, y, chord_spans)
            scope = distinct_attacks(r for r in guitar if x <= r['slot_tick'] < y)
            source_rows = [r for r in rows if x <= r['slot_tick'] < y]
            clarity = _clarity(scope, source_rows, half_routes.get((x, y), route), detail, x, y, beat, legacy=legacy)
            if blocked:
                clarity['clear'] = False
            units.append(Unit(i, bar, x, y, level, signature, chord_spans, scope,
                              matrix[:, _local_slices(bar, x, y)] if matrix is not None else None, clarity, blocked))
    return units


def _quality_compatible(left, right):
    for a, z, _, _, q in left.harmony:
        for x, y, _, _, r in right.harmony:
            if a < y and x < z and q != r and not ({q, r} <= {'major', 'minor', 'sus'} and 'sus' in (q, r)):
                return False
    return True


def _independent_anchors(donor, target, clock, transpose):
    groups = [list(onset_clusters(unit.guitar)) for unit in (donor, target)]
    hits = []
    for left in groups[0]:
        for right in groups[1]:
            x, y = left[0]['slot_tick'], right[0]['slot_tick']
            if (x - donor.start != y - target.start
                    or clock is not None and abs((left[0]['start_us'] - round(clock.seconds(donor.start) * US))
                           - (right[0]['start_us'] - round(clock.seconds(target.start) * US))) > 42_000
                    and abs(clock.tick(left[0]['start_us'] / US) - donor.start
                            - clock.tick(right[0]['start_us'] / US) + target.start) > 18):
                continue
            if {r['pitch'] + transpose for r in left} & {r['pitch'] for r in right}:
                if any(x != a and y != b for a, b in hits):
                    return 2
                hits.append((x, y))
    return int(bool(hits))


def _cosine(a, b):
    left, right = a.ravel(), b.ravel()
    norm = np.linalg.norm(left) * np.linalg.norm(right)
    return float(left @ right / norm) if norm else 0.


def _compare(donor, target, clock, transpose=0):
    if not _quality_compatible(donor, target):
        return None
    if donor.spectrum is None or target.spectrum is None:
        if _independent_anchors(donor, target, clock, transpose) >= 2:
            return dict(method='independent_onsets', independent_onsets=2)
        return None
    a, b = donor.spectrum.astype(float), target.spectrum.astype(float)
    if transpose > 0:
        a, b = a[:-transpose], b[transpose:]
    elif transpose < 0:
        a, b = a[-transpose:], b[:transpose]
    if a.max() <= SILENT_DB or b.max() <= SILENT_DB:
        return None
    ra, rb = donor.clarity['other_rms_db'], target.clarity['other_rms_db']
    if ra is None or rb is None or abs(ra - rb) > 18:
        return None

    def power(matrix):
        relative = matrix - matrix.max()
        return np.where((relative >= -40) & (matrix > -84), 10 ** (relative / 24), 0.)

    ap, bp = power(a), power(b)
    full, lower = _cosine(ap, bp), _cosine(ap[:22], bp[:22])
    ea, eb = np.linalg.norm(ap, axis=0), np.linalg.norm(bp, axis=0)
    live_a, live_b = ea >= .14 * ea.max(), eb >= .14 * eb.max()
    overlap = float(np.count_nonzero(live_a & live_b) / np.count_nonzero(live_a | live_b))
    if full >= .71 and lower >= .65 and overlap >= .60 and _cosine(ea, eb) >= .78:
        return dict(method='acoustic_cqt', cosine=round(full, 4), low_cosine=round(lower, 4),
                    active_overlap=round(overlap, 4), other_rms_delta_db=round(rb - ra, 3))
    return None


def _pattern(unit, *, strong_only=False):
    result = defaultdict(set)
    for row in unit.guitar:
        if not strong_only or clear_attack(row):
            result[row['slot_tick'] - unit.start].add(row['pitch'])
    return result


def _variation_slots(left, right, *, legacy=False):
    a, b = _pattern(left, strong_only=True), _pattern(right, strong_only=True)
    all_a, all_b = (a, b) if legacy else (_pattern(left), _pattern(right))
    pitches = {t for t in a.keys() & b.keys() if a[t] - all_b[t] and b[t] - all_a[t]}
    only_a, only_b = a.keys() - all_b.keys(), b.keys() - all_a.keys()
    if len(only_a) >= 2 and len(only_b) >= 2:
        pitches.update(only_a | only_b)
    return pitches


def _variation(left, right, *, legacy=False):
    return bool(_variation_slots(left, right, legacy=legacy))


def _competing_pairs(target, pairs):
    compatible = [p for p in pairs if p[0].clarity['clear'] and not _variation(p[0], target)]
    acoustic = [p for p in compatible if p[2]['method'] == 'acoustic_cqt']
    if not acoustic:
        return compatible
    best = max(round(e['cosine'] * 10_000) for _, _, e in acoustic)
    # In a nearly identical recording, one changed attack can separate the
    # full spectra even though the bass and the rest of the phrase agree.
    return [p for p in acoustic if round(p[2]['cosine'] * 10_000) >= best - 600
            or best >= 9700 and round(p[2]['cosine'] * 10_000) >= best - 850 and p[2]['low_cosine'] >= .90]


def _local_variations(target, pairs):
    """Keep the evidence for a clear note that ruled out every available donor."""
    clear = [p for p in pairs if p[0].clarity['clear']]
    if not clear or target.clarity['clear']:
        return
    donor, _, _ = max(clear, key=lambda p: (p[2].get('cosine', 0.), p[0].clarity['clarity_score']))
    slots = _variation_slots(donor, target)
    donor_pitches = _pattern(donor)
    for note in target.guitar:
        at = note['slot_tick'] - target.start
        if at in slots and clear_attack(note) and note['pitch'] not in donor_pitches.get(at, ()):
            other = next((r for r in donor.guitar if r['slot_tick'] == donor.start + at and clear_attack(r)), None)
            if other is not None:
                yield dict(measure=target.measure, start_tick=note['slot_tick'], pitch=note['pitch'],
                           observation_ref=note['id'], comparison_ref=other['id'],
                           target_start_tick=target.start, donor_start_tick=donor.start,
                           rejected_reason='preserved_variation')


def _advantage(donor, target):
    if not donor.clarity['clear']:
        return False
    if donor.clarity['clarity_score'] - target.clarity['clarity_score'] >= .08:
        return True
    a, b = _pattern(donor), _pattern(target)
    return (sum(map(len, a.values())) > sum(map(len, b.values()))
            and all(pitches <= a.get(t, set()) for t, pitches in b.items()))


def _more_complete(left, right):
    a, b = _pattern(left), _pattern(right)
    return (left.clarity['clarity_score'] >= right.clarity['clarity_score'] - .03
            and sum(map(len, a.values())) > sum(map(len, b.values()))
            and all(pitches <= a.get(t, set()) for t, pitches in b.items()))


def _pair_record(donor, target, evidence):
    return dict(donor_measure=donor.measure, target_measure=target.measure,
                donor_start_tick=donor.start, donor_end_tick=donor.end,
                target_start_tick=target.start, target_end_tick=target.end,
                donor_observation_refs=sorted(r['id'] for r in donor.guitar),
                donor_clarity=donor.clarity['clarity_score'], target_clarity=target.clarity['clarity_score'],
                evidence=evidence)


def _phrase_runs(full):
    """Extend only consecutive, independently verified bars of the same move."""
    for i, j, transpose in full:
        phrase = []
        for k in range(abs(i - j)):
            part = full.get((i + k, j + k, transpose))
            if part is None or (phrase and (phrase[-1][0].end != part[0].start or phrase[-1][1].end != part[1].start)):
                break
            phrase.append(part)
        if len(phrase) >= 2:
            yield phrase, transpose


def _transposed_runs(units, clock, excluded_targets=()):
    groups = defaultdict(list)
    for u in units:
        if u.level != 'bar' or u.blocked or any(c[2] is None for c in u.harmony):
            continue
        shape = u.signature[-1]
        root = shape[0][2]
        signature = (*u.signature[:-1], tuple((a, z, (r - root) % 12, (b - root) % 12) for a, z, r, b in shape))
        groups[signature].append(u)
    full = {}
    for peers in groups.values():
        for left, right in combinations(peers, 2):
            transpose = (right.harmony[0][2] - left.harmony[0][2] + 6) % 12 - 6
            if not transpose or not (left.clarity['clear'] or right.clarity['clear']):
                continue
            if (left.clarity['clear'] and (right.start, right.end) not in excluded_targets
                    and (proof := _compare(left, right, clock, transpose))):
                full[left.index, right.index, transpose] = left, right, proof
            if (right.clarity['clear'] and (left.start, left.end) not in excluded_targets
                    and (proof := _compare(right, left, clock, -transpose))):
                full[right.index, left.index, -transpose] = right, left, proof
    for phrase, transpose in _phrase_runs(full):
        if len({chord[2] for d, _, _ in phrase for chord in d.harmony}) >= 2:
            yield phrase, transpose


def local_options(units, clock):
    groups = defaultdict(list)
    for unit in units:
        if not unit.blocked and all(c[2] is not None for c in unit.harmony):
            groups[unit.signature].append(unit)
    for peers in groups.values():
        options = defaultdict(list)
        for left, right in combinations(peers, 2):
            if left.index == right.index or not (left.clarity['clear'] or right.clarity['clear']):
                continue
            proof = _compare(left, right, clock)
            if proof is not None:
                options[right.start, right.end].append((left, right, proof))
                options[left.start, left.end].append((right, left, proof))
        yield from options.items()


def competing_donors(target, pairs, *, legacy=False):
    competing = [p for p in pairs if p[0].clarity['clear']] if legacy else _competing_pairs(target, pairs)
    peers = [d for d, _, _ in competing]
    if legacy and target.clarity['clear']:
        peers.append(target)
    disputed = {target.start + tick for a, b in combinations(peers, 2)
                for tick in _variation_slots(a, b, legacy=legacy)}
    return competing, peers, disputed


def find_matches(bars, routes, halves, local, rows_by_bar, harmony, contours, metrics, windows, protection, clock,
                 *, legacy=False):
    """Return disjoint target ranges. Every constituent bar has direct pair evidence."""
    units = _make_units(bars, routes, halves, local, rows_by_bar, harmony, contours, metrics, windows, protection,
                        legacy=legacy)
    rejections = [dict(measure=u.measure, start_tick=u.start, end_tick=u.end, rejected_reason=u.blocked)
                  for u in units if u.blocked]
    direct = []
    conflicted = set()
    for key, pairs in local_options(units, clock):
        target = pairs[0][1]
        competing, clear_peers, disputed = competing_donors(target, pairs, legacy=legacy)
        if disputed:
            conflicted.add(key)
            rejected = dict(measure=target.measure, start_tick=target.start, end_tick=target.end,
                            peers=sorted(u.measure for u in clear_peers), rejected_reason='conflicting_clear_peers')
            if not legacy:
                rejected['disputed_ticks'] = sorted(disputed)
            rejections.append(rejected)
        elif not competing and not legacy:
            rejections.extend(_local_variations(target, pairs))
        else:
            direct.extend(p for p in competing
                          if not any(d is not p[0] and _more_complete(d, p[0]) for d in clear_peers))

    def conflicts(unit):
        return any(a < unit.end and unit.start < z for a, z in conflicted)

    if legacy:
        direct = [(d, t, e) for d, t, e in direct if not conflicts(d) and not conflicts(t)]
    full = {(d.index, t.index, 0): (d, t, e) for d, t, e in direct if d.level == 'bar' and t.level == 'bar'}
    proposals = [([(d, t, e)], 0) for d, t, e in direct if _advantage(d, t)]
    for phrase, transpose in _phrase_runs(full):
        if any(_advantage(d, t) for d, t, _ in phrase):
            proposals.append((phrase, transpose))
    proposals.extend(_transposed_runs([u for u in units if not conflicts(u)] if legacy else units, clock, conflicted))

    def rank(proposal):
        phrase, transpose = proposal
        donor, target, _ = phrase[0]
        cosine = 0. if legacy else ordered_total(e.get('cosine', 0.) for _, _, e in phrase) / len(phrase)
        return (transpose != 0, -len(phrase), -(target.end - target.start), bool(transpose and donor.start > target.start),
                -cosine, -ordered_total(d.clarity['clarity_score'] for d, _, _ in phrase) / len(phrase), target.start, donor.start)

    matches = []
    covered, copied = [], []
    edges = []
    for phrase, transpose in sorted(proposals, key=rank):
        d, t, _ = phrase[0]
        end = phrase[-1][1].end
        if any(a < end and t.start < z for a, z in covered):
            continue
        proposed_edges = [((d.start, d.end), (t.start, t.end)) for d, t, _ in phrase]
        if match_has_cycle(edges + proposed_edges):
            continue
        level = 'phrase' if len(phrase) > 1 else t.level
        relation = 'transposed_phrase' if transpose else 'exact_phrase' if level == 'phrase' else 'same_pattern'
        matches.append(dict(id=f'match_{d.start}_{t.start}_{end}', granularity=level,
                            relation_kind=relation, transpose=transpose,
                            pairs=[_pair_record(d, t, e) for d, t, e in phrase]))
        covered.append((t.start, end))
        if not transpose:
            copied.append((t.start, end))
        edges.extend(proposed_edges)
    if legacy:
        for unit in units:
            if conflicts(unit):
                unit.clarity['clear'] = False
    else:
        rejections = [r for r in rejections if r['rejected_reason'] != 'preserved_variation'
                      or not any(a <= r['start_tick'] < z for a, z in copied)]
    details = [dict(measure=u.measure, start_tick=u.start, end_tick=u.end, grain=u.level,
                    meter=list(u.signature[0]), pickup=u.signature[1], relative_tick=u.signature[3],
                    duration_ticks=u.end - u.start, duration_seconds=round(clock.seconds(u.end) - clock.seconds(u.start), 6),
                    harmony=[dict(relative_tick=a, end_relative_tick=z,
                    root_pc=root, bass_pc=bass, quality_class=q) for a, z, root, bass, q in u.harmony],
                    **u.clarity) for u in units]
    return matches, details, rejections
