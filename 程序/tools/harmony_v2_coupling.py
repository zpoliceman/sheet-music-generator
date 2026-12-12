"""Match sung sub-phrases and score peer harmony on the projected measure grid."""
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from difflib import SequenceMatcher
import re

import numpy as np

from harmony_v2_theory import QUALITIES, main_vocal_note


GRID_TICKS = 240
NQUAL = len(QUALITIES)
NSTATES = 12 * NQUAL


@dataclass
class _BarVoice:
    pitch: np.ndarray
    midi: np.ndarray
    weight: np.ndarray
    onset: np.ndarray
    notes: set
    coverage: int


def _bar_voices(bars, vocal, segments):
    """Sample projected score time in eighths, retaining a partial final cell."""
    notes = sorted((n for n in vocal if main_vocal_note(n) and n['end_tick'] > n['start_tick']),
                   key=lambda n: n['start_tick'])
    key_starts = [s['start_tick'] for s in segments]
    result = []
    head = 0
    for bar in bars:
        start, end = bar['start_tick'], bar['end_tick']
        size = (end - start + GRID_TICKS - 1) // GRID_TICKS
        width = GRID_TICKS
        mass = np.zeros((size, 12))
        best_note = np.zeros(size)
        midi = np.full(size, -1, dtype=int)
        onset = np.zeros(size, dtype=bool)
        note_ids = set()
        coverage = 0
        covered_to = start
        while head < len(notes) and notes[head]['end_tick'] <= start:
            head += 1
        i = head
        while i < len(notes) and notes[i]['start_tick'] < end:
            note = notes[i]
            on, off = note['start_tick'], note['end_tick']
            lo, hi = max(start, on), min(end, off)
            if hi > lo:
                note_ids.add(i)
                coverage += max(0, hi - max(lo, covered_to))
                covered_to = max(hi, covered_to)
                first = min(size - 1, int((lo-start) / width))
                last = min(size - 1, int(np.ceil((hi-start)/width)) - 1)
                pitch = int(note['pitch_midi'])
                for cell in range(first, last+1):
                    a, b = max(lo, start+cell*width), min(hi, start+(cell+1)*width)
                    attack = cell == first and on >= start
                    onset[cell] |= attack
                    prominence = (b-a) / width + .35 * attack
                    if prominence > best_note[cell]:
                        midi[cell] = pitch
                        best_note[cell] = prominence
                    # An inferred key change inside a sustained note can change
                    # its scale degree without starting a new vocal note.
                    key = max(0, bisect_right(key_starts, a)-1)
                    while a < b:
                        stop = min(b, key_starts[key+1]) if key+1 < len(segments) else b
                        pc = (pitch-segments[key]['tonic_pc']) % 12
                        mass[cell, pc] += (stop-a) / width + .35 * attack
                        a, attack, key = stop, False, key+1
            i += 1
        weight = mass.max(axis=1)
        result.append(_BarVoice(mass.argmax(axis=1), midi, weight, onset, note_ids, coverage))
    return result


def _window_rows(voices):
    pitch, midi, weight, attack = (np.concatenate([getattr(v, name) for v in voices])
                                  for name in ('pitch', 'midi', 'weight', 'onset'))
    sounded = np.flatnonzero(weight)
    # Compare intervals at note attacks or pitch changes. A sustained vowel
    # contributes pitch coverage, but cannot manufacture a sequence of unisons.
    intervals = np.full(len(pitch), 127, dtype=np.int16)
    if len(sounded) >= 2:
        current, previous = sounded[1:], sounded[:-1]
        delta = midi[current] - midi[previous]
        used = attack[current] | (delta != 0)
        intervals[current[used]] = delta[used]
    return pitch, weight, intervals


def _similarities(rows):
    """Compare all windows in a meter group at offsets of -1, 0 and +1 eighth."""
    pitch, weight, intervals = (np.stack(values) for values in zip(*rows))
    best = np.zeros((len(rows), len(rows)))
    total_weight = weight.sum(axis=1)
    interval_count = (intervals != 127).sum(axis=1)
    # Keep one scalar per pair. Only the current comparison row needs
    # pitch, timing and interval grids for all its candidate partners.
    for i in range(len(rows)-1):
        others = slice(i+1, None)
        for shift in (-1, 0, 1):
            a = slice(max(0, shift), pitch.shape[1] + min(0, shift))
            b = slice(max(0, -shift), pitch.shape[1] + min(0, -shift))
            shared = np.minimum(weight[i, a], weight[others, b])
            denominator = total_weight[i] + total_weight[others] - shared.sum(axis=1)
            matches = (shared * (pitch[i, a] == pitch[others, b])).sum(axis=1)
            pitch_score = matches / np.maximum(denominator, 1e-9)

            left, right = intervals[i, a], intervals[others, b]
            both = (left != 127) & (right != 127)
            count = interval_count[i] + interval_count[others] - both.sum(axis=1)
            # A nearby step in the same direction carries partial contour support.
            partial = (np.sign(left) == np.sign(right)) & (np.abs(left-right) <= 2)
            agreement = (both * np.where(left == right, 1., .5 * partial)).sum(axis=1)
            contour = np.divide(agreement, count, out=pitch_score.copy(), where=count > 0)
            np.maximum(best[i, others], .78*pitch_score + .22*contour, out=best[i, others])
    return best


def find_melodic_repeats(measures, vocal, segments, boundaries):
    """Return direct weighted bar neighbors and the window pairs that generated them."""
    peers, links = {}, []
    first, last = boundaries['first_sounding_measure'], boundaries['last_sounding_measure']
    if first is None or last is None or not vocal:
        return peers, links
    bars = [m for m in measures if first <= m['play_measure'] <= last]
    voices = _bar_voices(bars, vocal, segments)
    for length, min_notes, min_ticks, threshold, multiplier in (
            (2, 3, 960, .74, 1.), (4, 6, 1920, .72, 1.3)):
        groups = defaultdict(list)
        for i in range(len(bars)-length+1):
            phrase = voices[i:i+length]
            if (sum(v.coverage for v in phrase) < min_ticks or
                    len(set.union(*(v.notes for v in phrase))) < min_notes):
                continue
            key = tuple((b['meter'], len(v.pitch)) for b, v in zip(bars[i:i+length], phrase))
            groups[key].append((bars[i]['play_measure'], _window_rows(phrase)))
        for entries in groups.values():
            if len(entries) < 2:
                continue
            starts, rows = zip(*entries)
            similarity = _similarities(rows)
            for a, b in zip(*np.nonzero(similarity >= threshold)):
                left, right = starts[a], starts[b]
                if right-left < length:
                    continue
                score = float(similarity[a, b])
                weight = score * multiplier
                links.append(dict(start_measure=left, peer_start_measure=right,
                                  length=length, similarity=score, weight=weight))
                for offset in range(length):
                    for m, p in ((left+offset, right+offset), (right+offset, left+offset)):
                        neighbors = peers.setdefault(m, {})
                        neighbors[p] = neighbors.get(p, 0.) + weight
    return peers, links


def _sung_lines(vocal):
    chars, notes = defaultdict(list), defaultdict(list)
    for c in vocal.get('lyrics', {}).get('characters', []):
        if c.get('line_index') is not None:
            chars[c['line_index']].append(c.get('text', ''))
    for n in vocal.get('quantized_notes', []):
        if main_vocal_note(n) and n.get('line_index') is not None and n['end_tick'] > n['start_tick']:
            notes[n['line_index']].append(n)
    lines = []
    for li, ns in notes.items():
        ns.sort(key=lambda n: n['start_tick'])
        pitches = [int(n['pitch_midi']) for n in ns]
        contour = tuple(b - a for a, b in zip(pitches, pitches[1:]))
        text = re.sub(r'[^\w]', '', ''.join(chars[li])).casefold()
        lines.append((ns[0]['start_tick'], max(n['end_tick'] for n in ns), text, contour, li))
    return sorted(lines)


def _bar_acoustic_vectors(measures, evidence):
    n = len(measures)
    chroma = np.zeros((n, 12))
    bass = np.zeros((n, 12))
    has_chroma = np.zeros(n, dtype=bool)
    has_bass = np.zeros(n, dtype=bool)
    if not len(evidence.start_ticks):
        return chroma, bass, has_chroma, has_bass
    starts, ends, active = evidence.start_ticks, evidence.end_ticks, evidence.active
    for i, bar in enumerate(measures):
        a, b = bar['start_tick'], bar['end_tick']
        ov = np.maximum(0, np.minimum(ends, b) - np.maximum(starts, a)) * active
        if not np.any(ov):
            continue
        tonic = bar['harmonic_tonic_pc']
        c = np.roll(ov @ evidence.chroma, -tonic)
        bs = np.roll(ov @ evidence.bass, -tonic)
        cn = float(np.linalg.norm(c))
        if cn > 1e-9:
            chroma[i] = c / cn
            has_chroma[i] = True
        bsum = float(bs.sum())
        if bsum > 1e-9:
            bass[i] = bs / bsum
            has_bass[i] = True
    return chroma, bass, has_chroma, has_bass


def find_repeat_sections(view, measures, evidence, boundaries):
    """Align returning vocal sections using lyrics, vocal contour and accompaniment chroma.

    Returns (section_links, consensus_groups):
      - section_links: list of verified pairwise aligned spans with acoustic/lyric stats
      - consensus_groups: list of dicts {'starts': [1-based measures], 'length': L}
        representing mutually consistent multi-visit spans for joint harmony decoding.
    """
    first_m = boundaries.get('first_sounding_measure')
    last_m = boundaries.get('last_sounding_measure')
    vocal = view.get('accepted_vocal_project', {})
    if first_m is None or last_m is None or not vocal:
        return [], []
    lines = _sung_lines(vocal)
    if len(lines) < 4 or not measures:
        return [], []
    n = len(measures)
    starts = [b['start_tick'] for b in measures]
    durs = [b['end_tick'] - b['start_tick'] for b in measures]
    chroma, bass, has_chroma, has_bass = _bar_acoustic_vectors(measures, evidence)

    def bar_pos(tick):
        i = max(0, min(n - 1, bisect_right(starts, tick) - 1))
        return i + (tick - starts[i]) / max(1, durs[i])

    def line_sim(a, b):
        t1, c1 = a[2], a[3]
        t2, c2 = b[2], b[3]
        same_text = False
        if len(t1) >= 2 and len(t2) >= 2:
            if t1 == t2:
                same_text = True
            elif min(len(t1), len(t2)) >= 0.75 * max(len(t1), len(t2)):
                same_text = SequenceMatcher(None, t1, t2, autojunk=False).ratio() >= 0.80
        mel = 0.
        if min(len(c1), len(c2)) >= 3:
            mel = SequenceMatcher(None, c1, c2, autojunk=False).ratio()
        return same_text, mel

    def bar_pair_ok(i, j, strict=False):
        mi, mj = measures[i], measures[j]
        if not (first_m <= mi['play_measure'] <= last_m and first_m <= mj['play_measure'] <= last_m):
            return False, 0., 1.
        if (mi['meter'] != mj['meter'] or durs[i] != durs[j] or mi.get('pickup') or mj.get('pickup')
                or mi['harmonic_tonic_pc'] != mj['harmonic_tonic_pc']
                or mi['harmonic_mode'] != mj['harmonic_mode']):
            return False, 0., 1.
        if not (has_chroma[i] and has_chroma[j]):
            return False, 0., 1.
        cc = float(chroma[i] @ chroma[j])
        both_b = bool(has_bass[i] and has_bass[j])
        bov = float(np.minimum(bass[i], bass[j]).sum()) if both_b else 1.
        min_cc = 0.75 if strict else 0.72
        if cc < min_cc:
            return False, cc, bov
        if both_b and bov < 0.35 and cc < 0.85:
            return False, cc, bov
        return True, cc, bov

    line_pos = [bar_pos(l[0]) for l in lines]
    raw_spans = []
    for lag in range(4, n - 3):
        matched = []
        for k, line_a in enumerate(lines):
            p_a = line_pos[k]
            cand = []
            for j in range(k + 1, len(lines)):
                diff = abs((line_pos[j] - p_a) - lag)
                if diff <= 0.42:
                    same_txt, mel = line_sim(line_a, lines[j])
                    if same_txt or mel >= 0.65:
                        cand.append((not same_txt, diff, -mel, j, same_txt, mel))
            if not cand:
                continue
            _, _, _, j, same_txt, mel = min(cand)
            i = max(0, min(n - 1, bisect_right(starts, line_a[0]) - 1))
            entry = i + int(line_a[0] - starts[i] > 0.57 * durs[i])
            stop_i = max(0, min(n - 1, bisect_right(starts, max(line_a[0], line_a[1] - 1)) - 1))
            stop = stop_i + int(line_a[1] - starts[stop_i] > 0.30 * durs[stop_i])
            stop = min(n - lag, max(entry + 1, stop))
            if entry < n - lag:
                matched.append((k, j, entry, stop, same_txt, mel))
        if len(matched) < 2:
            continue
        used_pos = set()
        for pos, first in enumerate(matched):
            if pos in used_pos:
                continue
            run = [first]
            used_pos.add(pos)
            for idx in range(pos + 1, len(matched)):
                p = matched[idx]
                prev = run[-1]
                dk, dj = p[0] - prev[0], p[1] - prev[1]
                if 1 <= dk <= 2 and dj == dk and p[2] - prev[3] <= 2:
                    run.append(p)
                    used_pos.add(idx)
                elif p[0] - prev[0] > 2:
                    break
            if len(run) < 2:
                continue
            a = run[0][2]
            z = run[-1][3]
            # Extend right edge cleanly up to the next line if both passes remain locked at lag.
            tail_k, tail_j = run[-1][0], run[-1][1]
            if tail_k + 1 < len(lines) and tail_j + 1 < len(lines):
                t_next, u_next = lines[tail_k + 1][0], lines[tail_j + 1][0]
                ni = max(0, min(n - 1, bisect_right(starts, t_next) - 1))
                near = ni + int(t_next - starts[ni] > 0.57 * durs[ni])
                if z <= near <= z + 1 and ni + lag < n and abs((u_next - t_next) - (starts[ni + lag] - starts[ni])) <= 0.35 * durs[ni]:
                    z = near
            z = min(z, n - lag, a + lag)
            if z - a < 4:
                continue
            # Split into maximal acoustically compatible sub-runs.
            cur = []
            sub_runs = []
            for i in range(a, z):
                ok, cc, bov = bar_pair_ok(i, i + lag, strict=False)
                if ok:
                    cur.append((i, cc, bov))
                elif cur:
                    sub_runs.append(cur)
                    cur = []
            if cur:
                sub_runs.append(cur)
            for sub in sub_runs:
                if len(sub) < 4:
                    continue
                lo, hi = sub[0][0], sub[-1][0] + 1
                sub_lines = [p for p in run if p[2] < hi and p[3] > lo]
                if len(sub_lines) < 2:
                    continue
                same_cnt = sum(p[4] for p in sub_lines)
                mean_cc = float(np.mean([x[1] for x in sub]))
                mean_bov = float(np.mean([x[2] for x in sub]))
                strong_frac = sum(
                    x[1] >= 0.78 and (x[2] >= 0.45 or not (has_bass[x[0]] and has_bass[x[0] + lag]))
                    for x in sub
                ) / len(sub)
                min_mean = 0.80 if same_cnt >= 0.75 * len(sub_lines) else 0.84
                if mean_cc < min_mean or strong_frac < 0.75:
                    continue
                raw_spans.append(dict(
                    start_measure=measures[lo]['play_measure'],
                    peer_start_measure=measures[lo + lag]['play_measure'],
                    length=hi - lo,
                    chroma_cosine=round(mean_cc, 4),
                    bass_overlap=round(mean_bov, 4),
                    same_text_lines=same_cnt,
                    paired_lines=len(sub_lines),
                ))

    # Deduplicate overlapping spans at the same lag, preferring longer & higher-chroma spans.
    by_lag = defaultdict(list)
    for sp in raw_spans:
        by_lag[sp['peer_start_measure'] - sp['start_measure']].append(sp)
    section_links = []
    for lag, spans in sorted(by_lag.items()):
        spans.sort(key=lambda s: (-s['length'], -s['same_text_lines'], -s['chroma_cosine'], s['start_measure']))
        kept = []
        for sp in spans:
            a1, b1 = sp['start_measure'], sp['start_measure'] + sp['length']
            if any(max(a1, k['start_measure']) < min(b1, k['start_measure'] + k['length']) for k in kept):
                continue
            kept.append(sp)
        section_links.extend(sorted(kept, key=lambda s: s['start_measure']))

    # Build multi-visit consensus groups from longest aligned section spans first
    # so short outro echoes (e.g. a 4-bar tail) never fragment a longer verse/chorus.
    by_play = {m['play_measure']: idx for idx, m in enumerate(measures)}
    ranked = sorted(
        section_links,
        key=lambda s: (-s['length'], -s['same_text_lines'], -s['chroma_cosine'], s['start_measure']),
    )
    consensus_groups = []
    occupied = set()
    for seed in ranked:
        a0, b0, length = seed['start_measure'], seed['peer_start_measure'], seed['length']
        if length < 4:
            continue
        # Trim seed to bars that pass strict pairwise acoustic compatibility and are unoccupied.
        cur = []
        best_run = []
        for off in range(length):
            u, v = a0 + off, b0 + off
            if u not in occupied and v not in occupied and bar_pair_ok(by_play[u], by_play[v], strict=True)[0]:
                cur.append(off)
                if len(cur) > len(best_run):
                    best_run = cur
            else:
                cur = []
        if len(best_run) < 4:
            continue
        lo, run_len = best_run[0], len(best_run)
        best_starts = [a0 + lo, b0 + lo]
        best_lo, best_len = lo, run_len
        best_gain = run_len * (len(best_starts) - 1)
        # Try keeping full run_len or trimming up to 2 bars at either edge when that unlocks
        # additional full visits (e.g. a 3-pass chorus saving strictly more bars than a 2-pass span).
        for trim_l in range(0, min(3, run_len - 4) + 1):
            for trim_r in range(0, min(3, run_len - trim_l - 4) + 1):
                cur_lo = lo + trim_l
                cur_len = run_len - trim_l - trim_r
                starts_list = [a0 + cur_lo, b0 + cur_lo]
                cand_starts = set()
                for other in ranked:
                    oa, ob, ol = other['start_measure'], other['peer_start_measure'], other['length']
                    for ref in list(starts_list):
                        if oa <= ref and ref + cur_len <= oa + ol:
                            cand_starts.add(ob + (ref - oa))
                        if ob <= ref and ref + cur_len <= ob + ol:
                            cand_starts.add(oa + (ref - ob))
                for cs in sorted(cand_starts):
                    if cs in starts_list or any(abs(cs - s) < cur_len for s in starts_list):
                        continue
                    if any((cs + off) in occupied for off in range(cur_len)):
                        continue
                    if all(bar_pair_ok(by_play[s + off], by_play[cs + off], strict=False)[0]
                           for s in starts_list for off in range(cur_len)):
                        starts_list.append(cs)
                gain = cur_len * (len(starts_list) - 1)
                if (gain, len(starts_list), cur_len) > (best_gain, len(best_starts), best_len):
                    best_gain = gain
                    best_starts = starts_list
                    best_lo, best_len = cur_lo, cur_len
        best_starts.sort()
        consensus_groups.append(dict(starts=best_starts, length=best_len))
        for s in best_starts:
            for off in range(best_len):
                occupied.add(s + off)
    consensus_groups.sort(key=lambda g: g['starts'][0])
    return section_links, consensus_groups


def _local_keys(bar, segments, key_starts):
    """Normalized within-bar intervals, including a modulation inside a bar."""
    start, end = bar['start_tick'], bar['end_tick']
    duration = end-start
    key = max(0, bisect_right(key_starts, start)-1)
    spans = []
    at = start
    while at < end:
        stop = min(end, key_starts[key+1]) if key+1 < len(segments) else end
        spans.append(((at-start)/duration, (stop-start)/duration, segments[key]['tonic_pc']))
        at, key = stop, key+1
    return spans


def coupling_bonuses(measures, peers, slots_by_measure, templates_by_measure, segments):
    """Integrate previous-decode votes in normalized time across the candidate slots.

    Exact interval overlap includes partial eighths and mid-bar key changes.
    The returned rhythm score is added once per bar template by the decoder.
    """
    state_bonus, rhythm_bonus = {}, {}
    key_starts = [s['start_tick'] for s in segments]
    by_number = {m['play_measure']: m for m in measures}
    shapes, observations, local_keys = {}, {}, {}
    linked_numbers = set(peers).union(*(neighbors.keys() for neighbors in peers.values()))
    for number in linked_numbers:
        bar = by_number[number]
        duration = bar['end_tick'] - bar['start_tick']
        spans = local_keys[number] = _local_keys(bar, segments, key_starts)
        events = bar['events']
        shapes[number] = tuple(e['at'] / duration for e in events) + (1.,)
        rows = []
        for event in events:
            a, b = event['at']/duration, event['end_at']/duration
            quality = QUALITIES.index(event['quality'])
            confidence = .35 + .65 * event['confidence']
            for lo, hi, tonic in spans:
                if lo < b and hi > a:
                    rel = (event['root_pc'] - tonic) % 12
                    rows.append((max(lo, a), min(b, hi), rel, quality, confidence))
        observations[number] = rows

    for number, neighbors in peers.items():
        if number not in slots_by_measure:
            continue
        bars_by_shape, votes = defaultdict(float), defaultdict(float)
        for peer, weight in neighbors.items():
            if peer == number or not observations[peer]:
                continue
            bars_by_shape[shapes[peer]] += weight * (.35 + .65 * by_number[peer]['confidence'])
            for a, b, root, quality, conf in observations[peer]:
                votes[a, b, root, quality] += weight * conf
        total = sum(bars_by_shape.values())
        if not total:
            continue
        bar = by_number[number]
        duration = bar['end_tick'] - bar['start_tick']
        for template in templates_by_measure[number]:
            normalized = tuple(t/duration for t in template)
            agreement = bars_by_shape[normalized] / total
            rhythm_bonus[number, template] = .55 * (1.2 - .5 * bar['confidence']) * agreement
        for (a, b), slot in slots_by_measure[number].items():
            left, right = a/duration, b/duration
            mass = np.zeros(NSTATES)
            for lo, hi, tonic in local_keys[number]:
                target_start, target_end = max(left, lo), min(right, hi)
                if target_end <= target_start:
                    continue
                for (x, y, rel, quality), weight in votes.items():
                    overlap = min(target_end, y) - max(target_start, x)
                    if overlap > 0:
                        state = ((rel+tonic) % 12) * NQUAL + quality
                        mass[state] += overlap * weight
            total_mass = mass.sum()
            if total_mass > 0:
                audio = slot.audio_unweighted
                deficit = audio.max() - audio
                attenuation = np.exp(-np.maximum(0., deficit-.45)/.75)
                scale = 2.35 * (1.25-.65*slot.confidence) * (right-left)
                state_bonus[number, a, b] = scale * attenuation * (mass / total_mass)
    return state_bonus, rhythm_bonus
