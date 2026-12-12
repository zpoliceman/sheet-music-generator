"""Realize decoded chords using local accompaniment, sung pitches and bass motion."""
from collections import defaultdict
from itertools import combinations
from dataclasses import dataclass

import numpy as np

from harmony_v2_theory import main_vocal_note, pitch_name


class _Observations:
    """Duration integrals of possibly overlapping observations in projected ticks."""

    def __init__(self, starts, ends, values):
        order = np.argsort(starts, kind="stable")
        self.starts = np.asarray(starts)[order]
        self.ends = np.asarray(ends)[order]
        self.last_end = np.maximum.accumulate(self.ends)
        self.values = values[order]

    def total(self, a, b):
        lo = self.last_end.searchsorted(a, side="right")
        hi = self.starts.searchsorted(b)
        widths = np.maximum(0, np.minimum(self.ends[lo:hi], b) - np.maximum(self.starts[lo:hi], a))
        return widths @ self.values[lo:hi]


def _normalized(values):
    total = values.sum()
    return values / total if total > 0 else values


def _peak(bass):
    # Silence and tied observations give no direction for a bass line.
    best = int(bass.argmax())
    return best if np.count_nonzero(bass == bass[best]) == 1 else None


def stepwise(bass, previous, following):
    """Recognize a neighboring semitone/tone or an intermediate bass on a short arc."""
    for neighbor in (previous, following):
        if neighbor is not None and (bass - neighbor) % 12 in (1, 2, 10, 11):
            return True
    if previous is not None and following is not None:
        for direction in (1, -1):
            before = (direction * (bass - previous)) % 12
            after = (direction * (following - bass)) % 12
            if before and after and before + after <= 6:
                return True
    return False


def _split_walks(measures, audio, last_sounding_measure):
    forced = {}
    for bar, following in zip(measures, measures[1:]):
        if (bar["play_measure"] == last_sounding_measure or bar["meter"] != "4/4"
                or bar.get("pickup") or len(bar["events"]) != 1):
            continue
        event, = bar["events"]
        if (event["quality"], event["at"], event["end_at"]) != ("m", 0, 1920):
            continue
        start = bar["start_tick"]
        halves = [audio.total(start + a, start + a + 960) for a in (0, 960)]
        first, second = (_normalized(h[12:24]) for h in halves)
        root = event["root_pc"]
        seventh = (root - 2) % 12
        if first[root] < .40 or second[seventh] < .42 or second[seventh] < 1.35 * second[root]:
            continue
        downbeat = following["start_tick"]
        next_bass = _peak(audio.total(downbeat, min(downbeat + 480, following["end_tick"]))[12:24])
        if next_bass is None or (root - next_bass) % 12 not in (3, 4, 5):
            continue
        halves_out = []
        for i, (features, bass_pc) in enumerate(zip(halves, (root, seventh))):
            at = i * 960
            part = dict(event, at=at, end_at=at + 960, confidence=float(np.clip(features[24] / 960, 0, 1)),
                        observed_bass_pc=_peak(features[12:24]))
            # The decoder awarded one score to the held chord. Allocate that score
            # across its realizations so consumers can still sum their breakdowns.
            if "score_breakdown" in event:
                part["score_breakdown"] = {
                    k: (value if i == 0 else 0.) if k in ("transition", "split") else value * .5
                    for k, value in event["score_breakdown"].items()
                }
            halves_out.append(part)
            forced[bar["play_measure"], at] = ("m7", bass_pc)
        bar["events"] = halves_out
    return forced


@dataclass
class _Slot:
    measure: int
    bar_ticks: int
    event: dict
    chroma: np.ndarray   # All three histograms use root-relative pitch classes.
    bass: np.ndarray
    vocal: np.ndarray
    vocal_ticks: np.ndarray
    neighbor_bass: int


def _choose(slot, previous, following, next_event, opening, bass_support=()):
    event = slot.event
    root, quality, degree = event["root_pc"], event["quality"], event["degree"]
    bass, c, v = slot.bass, slot.chroma, slot.vocal

    def connects(interval):
        return stepwise((root + interval) % 12, previous, following)

    def threshold(interval):
        return .75 if interval in bass_support else 1.

    if opening and quality in ("", "m"):
        third = 3 if quality == "m" else 4
        if bass[third] >= .70 and bass[0] < .08:
            return quality, (root + third) % 12
    elif quality == "":
        if ((bass[4] >= .38*threshold(4) and bass[4] > bass[0]*1.15)
                or (connects(4) and bass[4] >= .28*threshold(4) and bass[4] >= bass[0]*.90)):
            return "", (root + 4) % 12
        fifth = (root + 7) % 12
        if (bass[7] >= .50*threshold(7) and bass[7] > 1.50*bass[0]
                and (connects(7) or (next_event and next_event["root_pc"] == fifth))):
            return "", fifth
        if (bass[10] >= .55*threshold(10) and bass[10] > 1.80*bass[0]
                and following is not None and (root - following) % 12 in (3, 4)):
            return "", (root + 10) % 12
    elif quality == "m":
        if (bass[10] >= .42*threshold(10) and bass[10] > 1.30*bass[0]
                and (connects(10) or previous == root)):
            return "m7", (root + 10) % 12

    return _color(quality, degree, c, v, _vocal_clash(slot), _resolves(slot, next_event)), root


def _resolves(slot, next_event):
    root, degree = slot.event["root_pc"], slot.event["degree"]
    targets = {"V": ("", "m"), "V/V": ("", "sus4")}.get(degree, ("m",))
    return bool(next_event and (next_event["root_pc"] - root) % 12 == 5
                and next_event["quality"] in targets)


def _vocal_clash(slot):
    duration = slot.event["end_at"] - slot.event["at"]
    return slot.vocal[11] >= .45 and slot.vocal_ticks[11] >= min(480, .45 * duration)


def _color(quality, degree, c, v, sustained_clash, resolves):
    if quality == "m" and degree in {"ii", "iii", "vi", "i", "iv"}:
        if ((c[10] >= .11 or (c[10] >= .06 and c[10] + .12*v[10] >= .15))
                and c[10] >= 1.15*c[11] and not sustained_clash):
            quality = "m7"
    elif quality == "" and degree in {"V", "V/V", "V/vi", "V/ii", "V/iv"}:
        if ((c[10] >= .13 or (c[10] >= .08 and c[10] + .10*v[10] >= .17))
                and c[11] < .09 and (resolves or c[10] >= .17)):
            quality = "7"
    elif quality == "" and degree in {"I", "IV", "bVI", "bIII"}:
        if c[2] >= .22 and c[4] < .05:
            quality = "sus2"
        elif (c[11] >= (.18 if degree == "I" else .14)
              and c[11] >= 1.4*c[10] and v[0] < .45):
            quality = "maj7"
        elif c[2] >= .14 and c[4] >= .08 and c[11] < .10:
            quality = "add9"
    return quality


def _color_edges(peers, bars):
    """Fill short holes and the adjacent bar of a long, repeatedly matched phrase."""
    edges = {}
    for m, links in peers.items():
        for n, weight in (links.items() if hasattr(links, "items") else links):
            if m != n and weight > 0:
                pair = tuple(sorted((m, n)))
                edges[pair] = max(edges.get(pair, 0.), weight)
    direct = set(edges)
    by_distance = defaultdict(list)
    for m, n in edges:
        by_distance[n-m].append(m)
    for distance, starts in by_distance.items():
        run = []
        for at in sorted(starts) + [None]:
            if run and (at is None or at - run[-1] > 3):
                if run[-1] - run[0] >= 7:
                    for m in range(run[0]-1, run[-1]+2):
                        n = m + distance
                        if (m, n) in edges or m not in bars or n not in bars:
                            continue
                        if bars[m]["meter"] != bars[n]["meter"]:
                            continue
                        nearest = min(run, key=lambda i: abs(i-m))
                        edges[m, n] = edges[nearest, nearest+distance] / (1 + abs(nearest-m))
                run = []
            if at is not None:
                run.append(at)
    return edges, direct


def _conflicting(a, b):
    # Strong accompaniment evidence for an extension at one visit and its
    # near absence at another must survive both direct and transitive matches.
    for pc, strong in ((10, .13), (11, .14), (2, .20)):
        va = a.chroma[pc] + (.12 * a.vocal[10] if pc == 10 else 0.)
        vb = b.chroma[pc] + (.12 * b.vocal[10] if pc == 10 else 0.)
        lo, hi = sorted((va, vb))
        if hi >= strong and lo < .035:
            return True
    if a.event['quality'] == 'm' and _vocal_clash(a) != _vocal_clash(b):
        return True
    if a.event['quality'] == '' and a.event['degree'] in {'I', 'IV', 'bVI', 'bIII'}:
        tonic_sung = sorted((a.vocal[0], b.vocal[0]))
        if max(a.chroma[11], b.chroma[11]) >= .14 and tonic_sung[0] < .45 <= tonic_sung[1]:
            return True
    for left, right in ((a, b), (b, a)):
        if (left.chroma[10] >= .13 and left.chroma[10] >= 1.4*left.chroma[11]
                and right.chroma[11] >= .14 and right.chroma[11] >= 1.4*right.chroma[10]):
            return True
    if max(a.chroma[2], b.chroma[2]) >= .20:
        lo, hi = sorted((a.chroma[4], b.chroma[4]))
        if lo < .05 and hi >= .09:
            return True
    return False


def _bass_support(slot, links, slots, by_measure, decisions):
    """Keep the existing direct-peer bass votes independent of extension pooling."""
    votes = defaultdict(float)
    event = slot.event
    for number, weight in (links.items() if hasattr(links, 'items') else links):
        if number == slot.measure or weight <= 0:
            continue
        for i in by_measure.get(number, ()):
            peer = slots[i]
            other = peer.event
            if (other['quality'] != event['quality'] or
                    (other['root_pc']-other['harmonic_tonic_pc']) % 12 !=
                    (event['root_pc']-event['harmonic_tonic_pc']) % 12):
                continue
            lo = max(other['at']/peer.bar_ticks, event['at']/slot.bar_ticks)
            hi = min(other['end_at']/peer.bar_ticks, event['end_at']/slot.bar_ticks)
            if hi > lo:
                votes[(decisions[i][1]-other['root_pc']) % 12] += weight*(hi-lo)
    total = sum(votes.values())
    return {interval for interval, vote in votes.items() if vote >= .60*total}


def _bass_conflicting(a, b):
    """Preserve genuine bass polarity changes between returning visits."""
    for interval in (4, 7, 10):
        for left, right in ((a, b), (b, a)):
            if (left.bass[interval] >= .45 and left.bass[interval] > left.bass[0] * 1.15
                    and right.bass[0] >= .50 and right.bass[interval] < .15):
                return True
    for p1, p2 in ((4, 7), (4, 10), (7, 10)):
        for left, right in ((a, b), (b, a)):
            if left.bass[p1] >= .40 and right.bass[p2] >= .40 and left.bass[p2] < .15 and right.bass[p1] < .15:
                return True
    return False


def _pool_peer_bass(slots, by_measure, measures, peers, decisions, protected, opening_measures):
    """Symmetrically pool non-conflicting inversion decisions across coextensive direct peers."""
    def signature(i):
        slot = slots[i]
        e = slot.event
        return ((e["root_pc"] - e["harmonic_tonic_pc"]) % 12, e["quality"], e["degree"],
                e["at"] / slot.bar_ticks, e["end_at"] / slot.bar_ticks, e["root_pc"])

    keys = [signature(i) for i in range(len(slots))]
    edges, direct = _color_edges(peers, {b["play_measure"]: b for b in measures})
    neighbors = defaultdict(dict)
    for m, n in direct:
        weight = edges[m, n]
        for i in by_measure.get(m, ()):
            if (i in protected or keys[i][1] not in ("", "m")
                    or (slots[i].measure in opening_measures and slots[i].event["at"] == 0)):
                continue
            for j in by_measure.get(n, ()):
                if (j in protected or keys[i] != keys[j]
                        or (slots[j].measure in opening_measures and slots[j].event["at"] == 0)
                        or _bass_conflicting(slots[i], slots[j])):
                    continue
                neighbors[i][j] = neighbors[j][i] = weight

    seen = set()
    for start in sorted(neighbors):
        if start in seen:
            continue
        group, stack = [], [start]
        seen.add(start)
        while stack:
            i = stack.pop()
            group.append(i)
            for j in neighbors[i]:
                if j not in seen:
                    stack.append(j)
                    seen.add(j)
        if len({decisions[i][1] for i in group}) <= 1:
            continue
        if any(_bass_conflicting(slots[i], slots[j]) for i, j in combinations(group, 2)):
            continue
        group.sort()
        weights = [sum(neighbors[i].values()) * (slots[i].event["end_at"] - slots[i].event["at"])
                   for i in group]
        pooled_bass = np.average([slots[i].bass for i in group], weights=weights, axis=0)
        ref = slots[group[0]]
        root, quality = ref.event["root_pc"], ref.event["quality"]

        def group_connects(interval):
            target = (root + interval) % 12
            hits = [stepwise(target,
                             slots[i - 1].neighbor_bass if i else None,
                             slots[i + 1].neighbor_bass if i + 1 < len(slots) else None)
                    for i in group]
            return np.average(hits, weights=weights) >= .5

        chosen_bass = root
        chosen_quality = quality
        if quality == "":
            if ((pooled_bass[4] >= .38 and pooled_bass[4] > pooled_bass[0] * 1.15)
                    or (group_connects(4) and pooled_bass[4] >= .28 and pooled_bass[4] >= pooled_bass[0] * .90)):
                chosen_bass = (root + 4) % 12
            elif (pooled_bass[7] >= .50 and pooled_bass[7] > 1.50 * pooled_bass[0]
                  and (group_connects(7) or np.average(
                      [bool(i + 1 < len(slots) and slots[i + 1].event["root_pc"] == (root + 7) % 12)
                       for i in group], weights=weights) >= .5)):
                chosen_bass = (root + 7) % 12
            elif (pooled_bass[10] >= .55 and pooled_bass[10] > 1.80 * pooled_bass[0]
                  and np.average([bool(i + 1 < len(slots) and (root - slots[i + 1].neighbor_bass) % 12 in (3, 4))
                                  for i in group], weights=weights) >= .5):
                chosen_bass = (root + 10) % 12
        elif quality == "m":
            if (pooled_bass[10] >= .42 and pooled_bass[10] > 1.30 * pooled_bass[0]
                    and (group_connects(10) or np.average(
                        [bool(i and slots[i - 1].neighbor_bass == root) for i in group],
                        weights=weights) >= .5)):
                chosen_quality, chosen_bass = "m7", (root + 10) % 12

        for i in group:
            if chosen_bass != root:
                decisions[i] = chosen_quality, chosen_bass
            elif decisions[i][1] != root:
                s = slots[i]
                nxt = slots[i + 1].event if i + 1 < len(slots) else None
                decisions[i] = _color(s.event["quality"], s.event["degree"], s.chroma, s.vocal,
                                      _vocal_clash(s), _resolves(s, nxt)), root


def _pool_peer_colors(slots, by_measure, measures, peers, decisions, protected,
                      consensus_groups=()):
    # Only coextensive harmonic slots participate. A split or inversion at
    # one visit never lends its observations to a different chord.
    def signature(i):
        slot = slots[i]
        e = slot.event
        return ((e["root_pc"] - e["harmonic_tonic_pc"]) % 12, e["quality"], e["degree"],
                (decisions[i][1] - e["root_pc"]) % 12,
                e["at"] / slot.bar_ticks, e["end_at"] / slot.bar_ticks, e["root_pc"])

    keys = [signature(i) for i in range(len(slots))]
    # Pool aligned repeat-section classes first so an unrelated transitive link
    # (e.g. a chorus echoing a verse) never poisons a clean verse/chorus pair.
    handled = set()
    for cg in consensus_groups:
        starts, length = cg['starts'], cg['length']
        for off in range(length):
            ms = [s + off for s in starts]
            by_sig = defaultdict(list)
            for m in ms:
                for i in by_measure.get(m, ()):
                    if i in protected or keys[i][1] not in ("", "m") or keys[i][3]:
                        continue
                    by_sig[keys[i]].append(i)
            for group in by_sig.values():
                if len(group) < 2:
                    continue
                if any(_conflicting(slots[i], slots[j]) for i, j in combinations(group, 2)):
                    continue
                group.sort()
                weights = [slots[i].event["end_at"] - slots[i].event["at"] for i in group]
                chroma = np.average([slots[i].chroma for i in group], weights=weights, axis=0)
                vocal = np.average([slots[i].vocal for i in group], weights=weights, axis=0)
                resolution = [_resolves(slots[i], slots[i+1].event if i+1 < len(slots) else None)
                              for i in group]
                slot = slots[group[0]]
                quality = _color(slot.event["quality"], slot.event["degree"], chroma, vocal,
                                 _vocal_clash(slot), np.average(resolution, weights=weights) >= .5)
                for i in group:
                    decisions[i] = quality, decisions[i][1]
                    handled.add(i)

    edges, direct = _color_edges(peers, {b["play_measure"]: b for b in measures})
    neighbors = defaultdict(dict)
    for (m, n), weight in edges.items():
        for i in by_measure.get(m, ()):
            if i in protected or i in handled or keys[i][1] not in ("", "m") or keys[i][3]:
                continue
            for j in by_measure.get(n, ()):
                if j in protected or j in handled or keys[i] != keys[j] or _conflicting(slots[i], slots[j]):
                    continue
                if (m, n) not in direct:
                    # Neighboring windows suggest a location, not a match. Verify
                    # its own accompaniment and sung pitch distributions first.
                    c = np.minimum(slots[i].chroma, slots[j].chroma).sum()
                    v = np.minimum(slots[i].vocal, slots[j].vocal).sum()
                    if c < .70 or v < .50:
                        continue
                    weight_here = weight * c * v
                else:
                    weight_here = weight
                neighbors[i][j] = neighbors[j][i] = weight_here

    seen = set()
    for start in sorted(neighbors):
        if start in seen:
            continue
        group, stack = [], [start]
        seen.add(start)
        while stack:
            i = stack.pop()
            group.append(i)
            for j in neighbors[i]:
                if j not in seen:
                    stack.append(j)
                    seen.add(j)
        if any(_conflicting(slots[i], slots[j]) for i, j in combinations(group, 2)):
            continue
        group.sort()
        weights = [sum(neighbors[i].values()) * (slots[i].event["end_at"] - slots[i].event["at"])
                   for i in group]
        chroma = np.average([slots[i].chroma for i in group], weights=weights, axis=0)
        vocal = np.average([slots[i].vocal for i in group], weights=weights, axis=0)
        resolution = [_resolves(slots[i], slots[i+1].event if i+1 < len(slots) else None) for i in group]
        slot = slots[start]
        quality = _color(slot.event["quality"], slot.event["degree"], chroma, vocal, _vocal_clash(slot),
                         np.average(resolution, weights=weights) >= .5)
        for i in group:
            decisions[i] = quality, decisions[i][1]


def refine_harmony_colors_and_bass(measures, evidence, vocal, last_sounding_measure, peers=None,
                                   *, opening_measures=(), consensus_groups=()):
    """Refine planner-owned measures in place, after decoding the basic chord path.

    peers maps one-based performance measure numbers to directly matched weighted peers.
    Vocal notes and evidence must already share the projected tick timeline.
    """
    active = evidence.active
    features = np.column_stack((evidence.chroma, evidence.bass, evidence.confidence))
    audio = _Observations(evidence.start_ticks[active], evidence.end_ticks[active], features[active])
    notes = [n for n in vocal if main_vocal_note(n) and n["end_tick"] > n["start_tick"]]
    pcs = np.asarray([int(n["pitch_midi"]) % 12 for n in notes], dtype=int)
    voice = _Observations([n["start_tick"] for n in notes], [n["end_tick"] for n in notes],
                          np.eye(12)[pcs])
    forced = _split_walks(measures, audio, last_sounding_measure)
    slots = []
    by_measure = defaultdict(list)
    for bar in measures:
        start, number = bar["start_tick"], bar["play_measure"]
        for event in bar["events"]:
            a, b, root = start + event["at"], start + event["end_at"], event["root_pc"]
            sound = audio.total(a, b)
            observed = _peak(sound[12:24])
            chroma = np.roll(_normalized(sound[:12]), -root)
            bass = np.roll(_normalized(sound[12:24]), -root)
            sung = np.roll(voice.total(a, b), -root)
            by_measure[number].append(len(slots))
            slots.append(_Slot(number, bar["end_tick"] - start, event, chroma, bass, _normalized(sung),
                               sung, root if observed is None else observed))

    protected = set()

    def decide(index, bass_support=()):
        slot = slots[index]
        key = slot.measure, slot.event["at"]
        if key in forced:
            protected.add(index)
            return forced[key]
        if slot.measure == last_sounding_measure and index == by_measure[slot.measure][-1]:
            protected.add(index)
            return slot.event["quality"], slot.event["root_pc"]
        previous = slots[index - 1].neighbor_bass if index else None
        following = slots[index + 1] if index + 1 < len(slots) else None
        return _choose(slot, previous, following.neighbor_bass if following else None,
                       following.event if following else None,
                       slot.measure in opening_measures and slot.event["at"] == 0, bass_support)

    decisions = [decide(i) for i in range(len(slots))]
    if peers or consensus_groups:
        if peers:
            decisions = [decide(i, _bass_support(s, peers[s.measure], slots, by_measure, decisions))
                         if s.measure in peers else decisions[i] for i, s in enumerate(slots)]
            _pool_peer_bass(slots, by_measure, measures, peers, decisions, protected, opening_measures)
        _pool_peer_colors(slots, by_measure, measures, peers or {}, decisions, protected,
                          consensus_groups=consensus_groups)
    for slot, (quality, bass) in zip(slots, decisions):
        event = slot.event
        root, tonic, mode = event["root_pc"], event["harmonic_tonic_pc"], event["harmonic_mode"]
        name = pitch_name(root, tonic, mode) + quality
        if bass != root:
            name += "/" + pitch_name(bass, tonic, mode)
        event.update(quality=quality, bass_pc=bass, sounding_name=name)
    return measures
