"""Opt-in voice policy 3.3: measure-relative repetition and foreground decisions."""
from __future__ import annotations

from bisect import bisect_right
from collections import Counter, defaultdict
from statistics import median

from instrumental_entry_gate import KINDS
from polyphonic_ir_v3 import MELODIC_FAMILIES, PAD_FAMILIES, in_intervals
from score_export import PPQ

SLOT_TOLERANCE = .16 * PPQ


def _votes(n):
    return sum(v.startswith("other_") for v in n["views"])


def _tonal(n):
    return (n["family"] in MELODIC_FAMILIES | PAD_FAMILIES and n.get("acoustic_source") == "other"
            and not n.get("percussive_artifact") and (n.get("drum_band_share") or 0.) < .45
            and max(n["e_l"], n["e_r"]) >= 1.e-5 and n["end"] > n["start"])


def _attack(n, *, turn=False):
    if not _tonal(n):
        return False
    rise, energy = n["rise_dom"], n["rel_e"]
    if _votes(n) >= 2:
        return rise >= (.32 if turn else .38) and energy >= (.06 if turn else .24)
    # A loud single channel can complete a figure. It cannot establish one alone.
    return _votes(n) > 0 and rise >= (.50 if turn else .70) and energy >= .50


def _salience(n):
    return n["rel_e"] * (.5 + .5 * n["rise_dom"]) * (1 + .10 * _votes(n))


def _key(n):
    return n["start"], n["pitch"]


def _slot(n, clock, bars, starts):
    tick = clock.tick(n["start"])
    i = bisect_right(starts, tick + SLOT_TOLERANCE) - 1
    if i < 0 or tuple(bars[i]["meter"]) not in ((2, 4), (3, 4), (4, 4)):
        return None
    half = PPQ // 2
    nearest = starts[i] + round((tick - starts[i]) / half) * half
    if nearest >= bars[i]["end_tick"] or abs(tick - nearest) > SLOT_TOLERANCE:
        return None
    return nearest


def _regular_cycle(reference, cycle):
    # Small changes of the moving chord tone are allowed. Large intervals must
    # keep their direction; a transposed scale is not a periodic register jump.
    if any(abs(a["pitch"] - b["pitch"]) > 2 for a, b in zip(reference, cycle)):
        return False
    for a, b, x, y in zip(reference, reference[1:], cycle, cycle[1:]):
        delta = b["pitch"] - a["pitch"]
        if abs(delta) >= 3 and delta * (y["pitch"] - x["pitch"]) <= 0:
            return False
    return True


def _turn_templates(ticks, main, slots, period):
    templates = {}
    for offset in range(period):
        choices = defaultdict(list)
        for t in ticks[offset::period]:
            for n in slots.get(t + PPQ // 2, ()):
                interval = n["pitch"] - main[t]["pitch"]
                if 1 <= abs(interval) < 12 and _attack(n, turn=True):
                    choices[interval].append((t, n))
        if not choices:
            continue
        # One vote per cycle. Prefer the turn recurring in the most cycles.
        best = max(choices, key=lambda d: (len({t for t, _ in choices[d]}),
                                           sum(_salience(n) for _, n in choices[d]), -abs(d)))
        hits = choices[best]
        if len({t for t, _ in hits}) >= 2 and any(_votes(n) >= 2 or len(n["views"]) >= 2 for _, n in hits):
            templates[offset] = best
    return templates


def _patterns(slots, clock, meters, strong_ticks):
    """Test consecutive complete cycles. An incomplete last cycle never counts as a vote."""
    main = {}
    for t, rows in slots.items():
        attacks = [n for n in rows if _attack(n)]
        if attacks:
            main[t] = max(attacks, key=_salience)
    for start in sorted(main):
        if start not in meters:
            continue
        # An entire simple bar is also a 2-, 3- or 4-beat hypothesis.
        for period in sorted({1, 2, 3, 4, meters[start]}):
            ticks, reference = [], []
            while True:
                batch = [start + (len(ticks) + i) * PPQ for i in range(period)]
                if not all(t in main and t in meters for t in batch):
                    break
                cycle = [main[t] for t in batch]
                if reference and not _regular_cycle(reference, cycle):
                    break
                reference = reference or cycle
                ticks.extend(batch)
            if len(ticks) < 3 * period:
                continue
            notes = [main[t] for t in ticks]
            size = len(notes)
            # Do not extract two convenient notes from a dense arpeggio or a sweep.
            # Include attacks between grid slots, not just the selected notes.
            lo = bisect_right(strong_ticks, start - SLOT_TOLERANCE)
            hi = bisect_right(strong_ticks, ticks[-1] + PPQ - SLOT_TOLERANCE)
            if hi - lo > 2.5 * size:
                continue
            # Reject held pads, block changes, dense sweeps and one-view copies.
            if (sum(_votes(n) >= 2 for n in notes) < .65 * size
                    or sum(n["rise_dom"] >= .55 for n in notes) < .70 * size
                    or median(n["rel_e"] for n in notes) < .45
                    or sum(clock.tick(n["end"]) - clock.tick(n["start"]) > 1.25 * PPQ for n in notes) > .25 * size):
                continue
            stacked = sum(any(m["pitch"] != main[t]["pitch"] and _attack(m)
                              and _salience(m) >= .75 * _salience(main[t]) for m in slots[t]) for t in ticks)
            if stacked >= .40 * size:
                continue
            centers = [median(n["pitch"] for n in notes[i::period]) for i in range(period)]
            turns = _turn_templates(ticks, main, slots, period)
            spread = max(centers) - min(centers)
            if period == 1:
                if not turns or len({n["pitch"] for n in notes}) > 2:
                    continue
            elif spread < 5 and (spread < 3 or len(set(centers)) < 3) and not turns:
                continue
            # Never accept a repeated chord where only the loudest chord tone changes.
            if median(len([m for m in slots[t] if _votes(m) >= 2 and _attack(m)]) for t in ticks) >= 3:
                continue
            count = size // period
            # Preserve an observed partial repetition without manufacturing a missing attack.
            for i in range(period - 1):
                t = ticks[-1] + PPQ
                if t not in main or t not in meters or abs(main[t]["pitch"] - centers[i]) > 2:
                    break
                ticks.append(t)
            yield ticks, period, count, centers, turns, main


def _turn(tick, base, interval, candidates, spec, clock, zone):
    slot = tick + PPQ // 2
    target = base["pitch"] + interval
    candidates = [n for n in candidates if abs(n["pitch"] - target) <= 2 and n["pitch"] != base["pitch"]
                  and _tonal(n) and _votes(n)]
    candidates.sort(key=lambda n: (abs(n["pitch"] - target), -_salience(n), n["start"]))
    for n in candidates:
        if not n.get("rescue_reason") and len(n["views"]) >= 2 and _attack(n, turn=True):
            return n, "observed_turn"
    # Only the already established interval or a real nearby observation may be tested.
    if not hasattr(spec, "verify_motif_turn"):
        return None, None
    at = clock.seconds(slot)
    stop = min(clock.seconds(tick + PPQ), zone["end_seconds"])
    if not zone["start_seconds"] <= at < stop:
        return None, None
    for pitch in dict.fromkeys([target, *(n["pitch"] for n in candidates)]):
        measured = spec.verify_motif_turn(at, pitch, stop)
        if not measured:
            continue
        source = next((n for n in candidates if n["pitch"] == pitch), None)
        if source:
            return dict(source, **measured), "remeasured_turn"
        return dict(measured, start=at, end=measured["spectral_end"], pitch=pitch, program=base["program"], family=base["family"],
                    views={"motif_spectrum"}, ymt3_supported=False, percussive_artifact=False), "spectral_turn"
    return None, None


def detect_instrumental_motifs(events, bars, clock, *, section, zones=None, spec=None,
                               rescue_pool=(), inner_voices=(), pure_strum=False):
    """Return independent, source-backed phrases on the supplied clock. No observed onset is moved."""
    if pure_strum or section["kind"] not in KINDS or not bars or clock is None:
        return []
    starts = [b["start_tick"] for b in bars]
    meters = {t: b["meter"][0] for b in bars if b["meter"][1] == 4
              for t in range(b["start_tick"], b["end_tick"], PPQ)}
    proposals = []
    assigned = set()
    for zone in [section] if zones is None else zones:
        families = defaultdict(lambda: defaultdict(list))
        strong_ticks = defaultdict(list)
        turns = defaultdict(list)
        for n in events:
            if not _tonal(n) or not in_intervals(n["start"], [zone]) or not in_intervals(n["start"], [section]):
                continue
            if _votes(n) >= 2 and n["rel_e"] >= .16 and n["rise_dom"] >= .25:
                strong_ticks[n["family"]].append(clock.tick(n["start"]))
            tick = _slot(n, clock, bars, starts)
            if tick is not None:
                families[n["family"]][tick].append(n)
                assigned.add((tick, n["pitch"]))
        for n in [*rescue_pool, *inner_voices]:
            if _tonal(n) and in_intervals(n["start"], [zone]):
                tick = _slot(n, clock, bars, starts)
                if tick is not None:
                    turns[tick].append(dict(n, rescue_reason="motif_spectrum_only"))
        for family, slots in families.items():
            for ticks, period, count, centers, template, main in _patterns(
                    slots, clock, meters, sorted(strong_ticks[family])):
                proposals.append((ticks, period, count, centers, template, main, slots, turns, zone, family))
    # Prefer the longest run, then the shortest period that explains it.
    occupied, motifs = set(), []
    sid = section["section_id"]
    for ticks, period, count, centers, template, main, slots, turns, zone, family in sorted(
            proposals, key=lambda p: (-len(p[0]), p[1], p[0][0], p[-1])):
        if any((family, t) in occupied for t in ticks):
            continue
        mid = (max(centers) + min(centers)) / 2
        tiers = ["middle" if max(centers)-min(centers) < 7 else "low" if c < mid else "high" for c in centers]
        motif_id = f"{sid}_motif_{ticks[0]}_{family}"
        phrase_id = f"{motif_id}_phrase"
        records = []
        for index, t in enumerate(ticks):
            offset = index % period
            n = main[t]
            items = [(n, "primary_attack", "observed_attack")]
            if offset in template:
                sub = t + PPQ // 2
                turn, proof = _turn(t, n, template[offset], [*slots.get(sub, ()), *turns.get(sub, ())],
                                    spec, clock, zone)
                if turn and not (proof == "spectral_turn" and (sub, turn["pitch"]) in assigned):
                    items.append((turn, "intra_beat_turn", proof))
            for note, role, proof in items:
                end = min(note["end"], zone["end_seconds"], section["end_seconds"])
                records.append(dict(event_id=note.get("event_id", f"{motif_id}_{len(records)}"),
                    start_seconds=note["start"], end_seconds=end, pitch_midi=note["pitch"],
                    beat_slot=offset + (.5 if role == "intra_beat_turn" else 0),
                    cycle_index=index // period, phrase_id=phrase_id, motif_id=motif_id, motif_role=role,
                    register_tier=tiers[offset], verified_attack=True, verification=proof,
                    **{k: note[k] for k in ("spectral_rise","peak_error_semitones") if k in note}))
                if proof in ("spectral_turn", "remeasured_turn"):
                    records[-1]["spectral_evidence"] = {k: note[k] for k in (
                        "pan", "e_l", "e_r", "rise_dom", "rise_l", "rise_r", "rel_e", "oct_below_ratio",
                        "acoustic_source", "harmonicity", "drum_band_share")}
        if max(centers) - min(centers) < 3:
            # Repeating just one pitch does not establish a contour. Require
            # three consecutive complete turns at the same position.
            completed = defaultdict(set)
            for e in records:
                if e["motif_role"] == "intra_beat_turn" and e["cycle_index"] < count:
                    completed[e["beat_slot"]].add(e["cycle_index"])
            if not any(len(cycles) >= .8 * count and any(i+1 in cycles and i+2 in cycles for i in cycles)
                       for cycles in completed.values()):
                continue
        assigned.update((ticks[0] + round((e["cycle_index"] * period + e["beat_slot"]) * PPQ),
                         e["pitch_midi"]) for e in records)
        occupied.update((family, t) for t in ticks)
        motifs.append(dict(motif_id=motif_id, phrase_id=phrase_id, section_id=sid, family=family,
                           period_beats=period, cycle_count=count, partial_cycle_beats=len(ticks) % period,
                           start_seconds=records[0]["start_seconds"], end_seconds=max(e["end_seconds"] for e in records),
                           start_tick=ticks[0], end_tick=ticks[-1]+PPQ, register_tiers=tiers, events=records))
    return sorted(motifs, key=lambda m: (m["start_tick"], m["family"]))


def foreground_windows(events, bars, clock, section):
    """Two full bars at a time, with a final single bar joined to the preceding window."""
    starts = [b["start_tick"] for b in bars if not b.get("pickup") and b["start_tick"] >= section["start_tick"]]
    cuts = [section["start_seconds"]]
    # Include a slightly anticipated entrance in the new window.
    cuts.extend(clock.seconds(starts[i] - SLOT_TOLERANCE) for i in range(2, len(starts) - 1, 2))
    cuts.append(section["end_seconds"])
    windows = []
    for left, right in zip(cuts, cuts[1:]):
        rows = [n for n in events if left <= n["start"] < right and _attack(n) and _votes(n) >= 2]
        counts = Counter(n["family"] for n in rows)
        energy = Counter()
        for n in rows:
            energy[n["family"]] += max(n["e_l"], n["e_r"]) ** 2
        total = sum(energy.values())
        shares = {family: power / total for family, power in energy.items()}
        scores = {f: .5 * (counts[f] / len(rows) + shares[f]) for f in counts if counts[f] >= 2}
        preferred = max(scores, key=scores.get) if scores else None
        # Keep a continuous free line across uncertain windows. Only change its
        # instrument when both consensus onsets and physical energy agree.
        clear = (preferred in MELODIC_FAMILIES and counts[preferred] >= 3
                 and counts[preferred] >= .65 * len(rows) and shares[preferred] >= .65)
        windows.append(dict(start_seconds=left, end_seconds=right, attack_counts=dict(counts),
                            energy_share=shares, dominant_family=preferred,
                            free_source=preferred if clear else None))
    return windows


def _free_line(rows, excluded):
    """Strong free phrases require independent moving attacks, not a chord struck all at once."""
    by_family = defaultdict(list)
    for n in rows:
        if (n["family"] in MELODIC_FAMILIES and _key(n) not in excluded and _attack(n)
                and _votes(n) >= 2 and n["rel_e"] >= .35):
            by_family[n["family"]].append(n)
    lines = []
    for group in by_family.values():
        singles = [n for n in group if not any(m is not n and abs(m["start"] - n["start"]) < .055
                                               and m["pitch"] != n["pitch"] for m in group)]
        if len(singles) >= 2 and len({n["pitch"] for n in singles}) >= 2 and len(singles) >= len(group) / 2:
            lines.append(singles)
    return max(lines, key=lambda line: sum(_salience(n) for n in line), default=[])


def _string_line(rows, clock):
    # A non-periodic solo must stand on its own: distinct attacks, movement, no chord stack.
    strings = [n for n in rows if n["family"] == "strings_ensemble" and _tonal(n)]
    line = sorted((n for n in strings if _votes(n) >= 2 and n["rise_dom"] >= .6 and n["rel_e"] >= .55
                   and clock.tick(n["end"]) - clock.tick(n["start"]) <= 1.25 * PPQ), key=lambda n:n["start"])
    if len(line) < 4 or len({n["pitch"] for n in line}) < 3:
        return []
    if any(m is not n and m["pitch"] != n["pitch"] and _votes(m) >= 2
           and (abs(m["start"] - n["start"]) < .08 or
                min(m["end"], n["end"]) - max(m["start"], n["start"]) >= .14)
           for n in line for m in strings):
        return []
    return line


def arbitrate(voices, events, pool, motifs, windows, clock):
    """Route each motif event to one voice. Keep the same event ID in the phrase index."""
    source = {_key(n): n for n in [*pool, *events]}
    lead = voices["lead_voice"]
    inner = voices["inner_voices"]
    index = {(e["start_seconds"], e["pitch_midi"]): (m,e) for m in motifs for e in m["events"]}
    for w in windows:
        a, z = w["start_seconds"], w["end_seconds"]
        rows = [n for n in events if a <= n["start"] < z]
        hits = [(key,m,e) for key,(m,e) in index.items() if a <= key[0] < z]
        local = {m["motif_id"]:m for _,m,_ in hits}

        def covered(n):
            if not a <= n["start"] < z:
                return False
            tick = clock.tick(n["start"]) + SLOT_TOLERANCE
            return any(m["start_tick"] <= tick < m["end_tick"] for m in local.values())

        free = _free_line([n for n in rows if covered(n)] if hits else rows, index)
        if not hits:
            if w["dominant_family"] == "strings_ensemble" and not free:
                line = _string_line(rows, clock)
                if line:
                    w["string_foreground"] = True
                    selected = {_key(n) for n in line}
                    inner.extend(n for n in lead if a <= n["start"] < z and _key(n) not in selected)
                    lead = [n for n in lead if not a <= n["start"] < z]
                    inner = [n for n in inner if _key(n) not in selected]
                    lead.extend(dict(n, recovered_by="local_string_solo", rescue_verified=True,
                                     rescue_reason="local_string_solo") for n in line)
            continue
        # If two patterns coexist, only the one with the strongest recurring attacks can lead.
        strength = Counter()
        for key, m, e in hits:
            if e["motif_role"] == "primary_attack":
                strength[m["motif_id"]] += _salience(source[key])
        free_at = z
        if free:
            w["free_lead_family"] = free[0]["family"]
            # A solo may enter inside a window. Never let its later entrance erase the opening.
            first = min(n["start"] for n in free)
            first_tick = clock.tick(first)
            free_at = (a if first_tick - clock.tick(min(k[0] for k, _, _ in hits)) < PPQ
                       else clock.seconds(first_tick - SLOT_TOLERANCE))
        active = set()
        for key, m, e in hits:
            tick = clock.tick(key[0]) + SLOT_TOLERANCE
            concurrent = [mid for mid, other in local.items() if other["start_tick"] <= tick < other["end_tick"]]
            winner = max(concurrent, key=lambda mid: strength[mid], default=None)
            e["foreground"] = key[0] < free_at and m["motif_id"] == winner
            if e["foreground"]:
                active.add(m["motif_id"])
        w["foreground_motifs"] = sorted(active)
        old = [n for n in lead if covered(n)]
        lead = [n for n in lead if not covered(n)]
        if free:
            # Retain the free line even when an accompaniment note won the old skyline.
            family = free[0]["family"]
            lead.extend(n for n in old if n["start"] >= free_at and _key(n) not in index and n["family"] == family)
            retained = {_key(n) for n in lead}
            lead.extend(n for n in free if covered(n) and _key(n) not in retained)
        selected = {_key(n) for n in lead}
        inner.extend(n for n in old if _key(n) not in selected and _key(n) not in index)
        taken = {key for key, _, _ in hits}
        inner = [n for n in inner if _key(n) not in selected and _key(n) not in taken]
        for key, m, e in hits:
            n = source.get(key)
            if n is None:
                base = next(source[(r["start_seconds"],r["pitch_midi"])] for r in m["events"]
                            if r["motif_role"] == "primary_attack")
                n = dict(start=key[0], end=e["end_seconds"], pitch=key[1], family=m["family"],
                         program=base["program"], views={"motif_spectrum"}, ymt3_supported=False)
            if "spectral_evidence" in e:
                n = {**n, **e["spectral_evidence"]}
            note = dict(n, end=e["end_seconds"], verified_attack=True, rescue_verified=True,
                        recovered_by="repeating_instrumental_motif", rescue_reason=e["verification"])
            note.update({k:e[k] for k in ("phrase_id","motif_id","motif_role","register_tier","beat_slot")})
            note["event_id"] = e["event_id"]
            (lead if e["foreground"] else inner).append(note)
    voices.update(lead_voice=sorted(lead, key=_key), inner_voices=sorted(inner, key=_key), motif_voices=motifs)
    meta = voices["stream_meta"]
    meta["foreground_windows"] = windows
    if motifs or any(w.get("string_foreground") for w in windows):
        meta["free_voice_mode"] = meta["mode"]
        meta["mode"] = "local_foreground"
    return voices

