"""Separate principal, bass and inner voices before choosing guitar positions."""
from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import defaultdict
import math

import numpy as np
import soundfile as sf

from instrumental_entry_gate import _reopen_verified_leads, checked_path
from instrumental_onset_grid import nearest_onset_slot
from polyphonic_ir_v3 import (
    MELODIC_FAMILIES, NON_PITCHED_FAMILIES, PAD_FAMILIES, PolyphonicNoteEvent, StereoAnalyzer,
    basic_pitch_available, build_clean_events, in_intervals, load_ymt3_cache,
    is_percussive_artifact, run_stereo_bp_section, song_observations,
)


class _SectionAcoustics:
    """Prefer the other stem and fill its uncovered time span from accompaniment."""

    def __init__(self, other, accompaniment, observations, start, end, drums=None):
        self.primary = StereoAnalyzer(checked_path(other["path"]), other.get("offset_seconds", 0.), start, end,
                                      drums=drums)
        self.alternate = None
        if (accompaniment and accompaniment.get("path")
                and any(not self.primary.covers(n["start"]) for n in observations)):
            path = checked_path(accompaniment["path"])
            if path.is_file():
                self.alternate = StereoAnalyzer(path, accompaniment.get("offset_seconds", 0.), start, end,
                                                acoustic_source="accompaniment")
        self.valid = self.primary.valid or bool(self.alternate and self.alternate.valid)

    def at(self, seconds):
        if self.alternate and not self.primary.covers(seconds) and self.alternate.covers(seconds):
            return self.alternate
        return self.primary

    def measure_note(self, seconds, pitch, side=None):
        return self.at(seconds).measure_note(seconds, pitch, side)

    def note_diagnostics(self, seconds, pitch, end):
        return self.at(seconds).note_diagnostics(seconds, pitch, end)


def _onset_clusters(rows):
    clusters = []
    for note in sorted(rows, key=lambda row: (row["start"], -row["pitch"])):
        if clusters and note["start"] - clusters[-1][0]["start"] <= .048 + 1.e-9:
            clusters[-1].append(note)
        else:
            clusters.append([note])
    return clusters


def _other_votes(note):
    return sum(view.startswith("other_") for view in note["views"])


def _consensus_anchor(note):
    return _other_votes(note) >= 2 and note.get("rise_dom", 0.) >= .27 and note.get("rel_e", 0.) >= .20


def _inner_voice_evidence(groups):
    """Find the moving line below repeated chord tops, anchored by an exposed note."""
    runs = []
    for i, group in enumerate(groups):
        chord = [n for n in group if _other_votes(n) >= 2 and n["pitch"] >= 58
                 and n.get("rel_e", 0.) >= .12]
        if len(chord) < 2:
            continue
        top = max(chord, key=lambda n: n["pitch"])
        if (runs and runs[-1][-1][1]["pitch"] == top["pitch"]
                and top["start"] - runs[-1][-1][1]["start"] <= 1.25):
            runs[-1].append((i, top, chord))
        else:
            runs.append([(i, top, chord)])

    supported = set()
    for run in runs:
        if len(run) < 3:
            continue
        first, last = run[0][0], run[-1][0]
        top_pitch = run[0][1]["pitch"]
        exposed = [group[0] for group in groups[max(0, first - 1):last + 2]
                   if len(group) == 1 and _consensus_anchor(group[0])
                   and 3 <= top_pitch - group[0]["pitch"] <= 12]
        for anchor in exposed:
            line = []
            for _, top, chord in run:
                if abs(top["start"] - anchor["start"]) > 2.7:
                    continue
                choices = [n for n in chord if n["pitch"] >= 58 and 3 <= top_pitch - n["pitch"] <= 12
                           and abs(n["pitch"] - anchor["pitch"]) <= 2
                           and n["rel_e"] >= .30 * top["rel_e"]]
                if choices:
                    line.append(max(choices, key=lambda n: (n["rel_e"] + n["rise_dom"] * .35, n["pitch"])))
            strong = [n for n in line if _consensus_anchor(n)]
            pitches = [n["pitch"] for n in sorted([*line, anchor], key=lambda n: n["start"])]
            moving = any(1 <= abs(a - b) <= 3 for a, b in zip(pitches, pitches[1:]))
            if (len(strong) >= 2 and moving
                    and any(abs(n["start"] - anchor["start"]) <= .80 for n in strong)):
                supported.update(id(n) for n in line)
    return supported


def _repeated_inner_line(groups, inner, bars, clock):
    """Extend an exposed inner line when several attacks match another measure."""
    if not inner or clock is None or not bars:
        return {}
    starts = [bar["start_tick"] for bar in bars]
    attacks, templates = defaultdict(list), defaultdict(dict)
    for group in groups:
        slot = nearest_onset_slot(clock, group[0]["start"], bars,
                                  {"start_tick": starts[0], "end_tick": bars[-1]["end_tick"]}, starts)
        if slot is None:
            continue
        i = bisect_right(starts, slot) - 1
        relative = slot - starts[i]
        attacks[i].append((relative, group))
        exposed = len(group) == 1 and _consensus_anchor(group[0])
        for n in group:
            if id(n) in inner or exposed:
                templates[i].setdefault(relative, n["pitch"])
    matched = {}
    for i, entries in attacks.items():
        best = []
        for j, pattern in templates.items():
            if (i == j or abs(i - j) > 4 or len(pattern) < 3
                    or bars[i]["end_tick"] - starts[i] != bars[j]["end_tick"] - starts[j]):
                continue
            hits = []
            for slot, group in entries:
                pitch = pattern.get(slot)
                match = next((n for n in group if n["pitch"] == pitch and _other_votes(n) >= 1
                              and len(n["views"]) >= 2
                              and n.get("rel_e", 0.) >= .14), None)
                if match is not None:
                    hits.append((group, match))
            if len(hits) > len(best):
                best = hits
        if len(best) >= 3 and sum(_consensus_anchor(n) for _, n in best) >= 2:
            matched.update((id(group), note) for group, note in best)
    return matched


def _voice_score(note, group, preferred_family, inner, strong_other, repeated):
    energy = note.get("rel_e", .5)
    rise = note.get("rise_dom", .5)
    votes = _other_votes(note)
    high = max(n["pitch"] for n in group)
    score = (.38 + .44 * energy + .38 * rise + .09 * min(3, votes)
             - .075 * min(18, high - note["pitch"])
             + .15 * (note["family"] == preferred_family))
    if strong_other and note["views"] == {"acc_mid"}:
        score -= 2.35
    if votes == 1 and rise < .12:
        score -= .75
    if len(note["views"]) == 1 and energy < .08:
        score -= .95
    ratio = note.get("oct_below_ratio", 0.)
    if ratio >= .85 and not (note["family"] == "piano" and energy >= .65 and ratio < 1.6):
        if any(n["pitch"] == note["pitch"] - 12 and _consensus_anchor(n) for n in group):
            score -= .90
    score -= .45 * (note.get("drum_band_share") or 0.)
    if id(note) in inner:
        score += 1.85
    if note is repeated:
        score += 2.05
    return score


def _holds_previous(previous, group, spec):
    note = group[0]
    if (previous is None or previous["end"] <= note["start"] + .07
            or max(n["pitch"] for n in group) > previous["pitch"] - 9):
        return False
    if not hasattr(spec, "holds_pitch"):
        return note["start"] - previous["start"] < .85
    energy = max(previous.get("e_l", 0.), previous.get("e_r", 0.))
    return spec.holds_pitch(note["start"], previous["pitch"], energy)


def _phrase_lead(groups, spec, preferred_family, bars, clock):
    # A state keeps its score, the last sounding note, its predecessor, and
    # this group's attack. The one HOLD state carries the best previous note.
    states = [(0., None, None, None)]
    foreground = [[n for n in group if n["family"] in MELODIC_FAMILIES] for group in groups]
    inner = _inner_voice_evidence([group for group in foreground if group])
    repeated = _repeated_inner_line(groups, inner, bars, clock)
    for group in groups:
        repeat = repeated.get(id(group))
        usable = [n for n in group if n["family"] in MELODIC_FAMILIES or
                  (n is repeat and n["rise_dom"] >= .30 and n.get("acoustic_source") == "other"
                   and (n.get("drum_band_share") or 0.) < .55)]
        if not usable:
            continue
        held = [_holds_previous(state[1], usable, spec) for state in states]
        strong_other = any(_consensus_anchor(n) for n in usable)
        candidates = []
        scores = [_voice_score(note, usable, preferred_family, inner, strong_other, repeat) for note in usable]
        for note, base in zip(usable, scores):
            best = None
            for state, blocked in zip(states, held):
                if blocked:
                    continue
                prior = state[1]
                leap = abs(note["pitch"] - prior["pitch"]) if prior is not None else 0
                score = state[0] + base - .023 * min(15, max(0, leap - 2))
                if best is None or score > best[0]:
                    best = (score, note, state, note)
            if best is not None:
                candidates.append(best)
        # Lower accompaniment would earn an attack score on a competing
        # path. Balance that score when the sustained lead explains the group.
        sustain_credit = max(0., max(scores) - .08)
        skip = max(((state[0] + (sustain_credit if blocked else -.18), state[1], state, None)
                    for state, blocked in zip(states, held)), key=lambda state: state[0])
        states = [*candidates, skip]

    selected = []
    state = max(states, key=lambda row: row[0])
    while state[2] is not None:
        if state[3] is not None:
            selected.append(state[3])
        state = state[2]
    return [{**n, "recovered_by": "repeated_inner_line", "rescue_verified": True,
             "rescue_reason": "repeated_inner_line"} if n["family"] in PAD_FAMILIES else n
            for n in reversed(selected)]


def _track_unified(clusters, low_cut, spec, preferred_family, zones, bars, clock):
    phrases, phrase = [], []
    previous_zone = None
    for cluster in clusters:
        group = sorted((n for n in cluster if n["pitch"] >= low_cut), key=lambda n: -n["pitch"])
        if not group:
            continue
        start = cluster[0]["start"]
        zone = next((i for i, span in enumerate(zones)
                     if span["start_seconds"] <= start < span["end_seconds"]), None)
        if phrase and (start - min(n["start"] for n in phrase[-1]) > 1.40 or zone != previous_zone):
            phrases.append(phrase)
            phrase = []
        phrase.append(group)
        previous_zone = zone
    if phrase:
        phrases.append(phrase)
    lead = [note for phrase in phrases for note in _phrase_lead(phrase, spec, preferred_family, bars, clock)]
    selected = {(n["start"], n["pitch"]) for n in lead}
    return lead, [n for cluster in clusters for n in cluster if (n["start"], n["pitch"]) not in selected]


def extract_stream_skyline(rows, *, side=None, spec=None, preferred_family=None, zones=(), bars=(), clock=None):
    clusters = _onset_clusters(rows)
    if not clusters:
        return [], []
    upper_ref = float(np.percentile([max(n["pitch"] for n in cluster) for cluster in clusters], 70))
    low_cut = 47 if upper_ref >= 58 else 36
    if side is None:
        return _track_unified(clusters, low_cut, spec, preferred_family, zones, bars, clock)
    lead, inner = [], []
    for cluster in clusters:
        notes = sorted(cluster, key=lambda row: -row["pitch"])
        candidates = [n for n in notes if n["pitch"] >= low_cut]
        if not candidates:
            inner.extend(notes)
            continue
        sign = 1. if side == "R" else -1.
        pitches = {n["pitch"] for n in candidates}

        def salience(note):
            return (1.35 * sign * note["pan"] + .75 * note["rel_e"] + .35 * min(len(note["views"]), 3) / 3
                    - .60 * max(0., note["oct_below_ratio"] - .50)
                    - .25 * (note["pitch"] >= 70 and note["pitch"] - 12 in pitches))

        top = max(candidates, key=salience)
        lead.append({**top, "cluster_size": len(notes)})
        inner.extend(n for n in notes if n is not top)
    return lead, inner


def _side_metrics(side, events, lead):
    pitches = [n["pitch"] for n in lead]
    changes = [abs(right - left) for left, right in zip(pitches, pitches[1:])]
    steps = sum(1 <= change <= 5 for change in changes) / max(1, len(changes))
    changing = sum(change > 0 for change in changes) / max(1, len(changes))
    cluster_sizes = [n["cluster_size"] for n in lead]
    count = len(lead)
    mc = sum(cluster_sizes) / max(1, count)
    big_cl = sum(size >= 3 for size in cluster_sizes) / max(1, count)
    median = float(np.median(pitches)) if count else 0.
    score = (1.40 * max(0., 1.4 - .55 * (mc - 1)) - 1.40 * big_cl + .90 * steps + .55 * changing
             + .14 * min(len({pitch % 12 for pitch in pitches}), 7)
             + .45 * min(1., math.log1p(count) / math.log1p(14))
             + .35 * sum(n["rel_e"] for n in lead) / max(1, count) + .30 * (52 <= median <= 84))
    return dict(side=side, score=score, n_lead=count, n_all=len(events), mc=mc, big_cl=big_cl)


def _split_foreground(events):
    pans = np.asarray([n["pan"] for n in events])
    low, high = np.percentile(pans, [10, 90])
    if high - low < .45 or (pans < -.12).sum() < 4 or (pans > .08).sum() < 4:
        return None
    center_l, center_r = np.percentile(pans, [20, 80])
    for _ in range(12):
        left = np.abs(pans - center_l) <= np.abs(pans - center_r)
        if not left.any() or left.all():
            return None
        center_l, center_r = float(pans[left].mean()), float(pans[~left].mean())
    if center_r - center_l < .48:
        return None
    center = (center_l + center_r) / 2
    if center_l < -.10 and center_r > .10:
        center = min(.02, max(-.02, center))
    left_ev = [n for n in events if n["pan"] < center]
    right_ev = [n for n in events if n["pan"] >= center]
    if min(len(left_ev), len(right_ev)) < 4:
        return None
    left_lead, _ = extract_stream_skyline(left_ev, side="L")
    right_lead, _ = extract_stream_skyline(right_ev, side="R")
    if not left_lead or not right_lead:
        return None
    left = _side_metrics("L", left_ev, left_lead)
    right = _side_metrics("R", right_ev, right_lead)
    strum = max(left["big_cl"], right["big_cl"]) >= .35 and abs(left["mc"] - right["mc"]) >= .70
    hard_pan = center_r - center_l >= .68 and min(len(left_lead), len(right_lead)) >= 8
    if not (strum or hard_pan):
        return None
    if right["score"] >= left["score"]:
        side, lead, opposite = "R", right_lead, left_ev
    else:
        side, lead, opposite = "L", left_lead, right_ev
    return side, lead, opposite, {
        "split_reason": "strum_vs_lead" if strum else "hard_pan",
        "center_l": center_l, "center_r": center_r, "split_threshold": center,
        "left": left, "right": right,
    }


def _echo_blocked(note, lead, spec, side):
    for other in lead:
        if other["pitch"] != note["pitch"] or abs(other["start"] - note["start"]) > .22:
            continue
        earlier, later = sorted((note["start"], other["start"]))
        if not spec.has_restrike(note["pitch"], earlier, later, side):
            return True
    return False


def _blocked_attack(note, lead, spec, side, *, collision=.085):
    return (any(abs(n["start"] - note["start"]) <= collision and n["pitch"] != note["pitch"] for n in lead)
            or _echo_blocked(note, lead, spec, side))


def _motivic_verify(lead, candidates, bars, clock, spec, side, zones):
    if not bars:
        return []
    bar_notes = defaultdict(list)
    bar_starts = [bar["start_tick"] - 60 for bar in bars]
    for note in lead:
        tick = clock.tick(note["start"])
        idx = bisect_right(bar_starts, tick) - 1
        if idx >= 0 and tick < bars[idx]["end_tick"] - 60:
            relative_tick = round((tick - bars[idx]["start_tick"]) / 120) * 120
            bar_notes[idx].append((relative_tick, note))
    motifs = {idx: {(tick, note["pitch"]) for tick, note in group} for idx, group in bar_notes.items()}
    rise_key = f"rise_{side.lower()}"
    added = []
    for idx, group in sorted(bar_notes.items()):
        if len(group) < 4:
            continue
        for other_idx, other_group in sorted(bar_notes.items()):
            if other_idx == idx or len(other_group) < 2:
                continue
            shared = len(motifs[idx] & motifs[other_idx])
            if shared < 2 or shared / min(len(motifs[idx]), len(motifs[other_idx])) < .45:
                continue
            bar = bars[other_idx]
            for tick, reference in group:
                target_tick = bar["start_tick"] + tick
                if not bar["start_tick"] <= target_tick < bar["end_tick"]:
                    continue
                estimate = clock.seconds(target_tick)
                if not in_intervals(estimate, zones) or any(abs(n["start"] - estimate) <= .11 for n in lead):
                    continue
                options = [n for n in candidates if n["pitch"] == reference["pitch"]
                           and abs(n["start"] - estimate) <= .11 and n[rise_key] >= .25]
                if options:
                    candidate = min(options, key=lambda n: (abs(n["start"] - estimate), -n["bp_onset"], n["start"]))
                    note = {**candidate, "recovered_by": "motivic_bp"}
                else:
                    acoustic = spec.measure_note(estimate, reference["pitch"], side)
                    if acoustic[rise_key] < .42 or acoustic["rel_e"] < .10:
                        continue
                    note = {**acoustic, "start": round(estimate, 6),
                            "end": round(estimate + min(.35, reference["end"] - reference["start"]), 6),
                            "pitch": reference["pitch"], "family": reference["family"], "program": reference["program"],
                            "views": {"motivic_stft"}, "ymt3_supported": False, "recovered_by": "motivic_stft"}
                note.update(spec.note_diagnostics(note["start"], note["pitch"], note["end"]))
                if (in_intervals(note["start"], zones) and not is_percussive_artifact(note)
                        and not _blocked_attack(note, lead, spec, side)):
                    lead.append(note)
                    added.append(note)
    return added


def _recover_stereo_lead(lead, opposite, events, spec, side, bars, clock, zones, strum, allow_basic_pitch):
    pitch_center = float(np.median([n["pitch"] for n in lead]))
    if strum:
        opposite_times = sorted(n["start"] for n in opposite)
        lead = [n for n in lead if not (n["pitch"] >= pitch_center + 9 and abs(n["pan"]) < .32
                                      and bisect_left(opposite_times, n["start"] - .06)
                                      < bisect_right(opposite_times, n["start"] + .06))]
    rise_key = f"rise_{side.lower()}"
    view = f"other_soft_{side.lower()}"
    pitches = [n["pitch"] for n in lead] or [60]
    pitch_low, pitch_high = max(48, min(pitches) - 7), max(pitches) + 3
    for note in opposite:
        if (view in note["views"] and pitch_low <= note["pitch"] <= pitch_high and note[rise_key] >= .20
                and not _blocked_attack(note, lead, spec, side, collision=.075)):
            lead.append({**note, "recovered_by": f"ymt3_{view}_co_pitch"})
    lead.sort(key=lambda n: (n["start"], n["pitch"]))
    count_bp = count_motif = 0
    if strum and allow_basic_pitch:
        candidates = [{**n, **spec.note_diagnostics(n["start"], n["pitch"], n["end"]),
                       "views": {n["view"]}, "ymt3_supported": False}
                      for n in run_stereo_bp_section(spec, side) if in_intervals(n["start"], zones)]
        candidates = [n for n in candidates if not is_percussive_artifact(n)]
        pitches = [n["pitch"] for n in lead] or [60]
        pitch_low = max(48, min(pitches) - 5)
        pitch_high = min(max(pitches) + 2, int(np.median(pitches)) + 7)
        by_pitch = defaultdict(list)
        for event in events:
            by_pitch[event["pitch"]].append(event)
        sign = 1 if side == "R" else -1
        for note in candidates:
            rise = note[rise_key]
            if not (pitch_low <= note["pitch"] <= pitch_high and note["bp_onset"] >= .42
                    and rise >= .48 and note["rel_e"] >= .12 and note["oct_below_ratio"] < .65):
                continue
            if sign * note["pan"] < .05 and not (rise >= .72 and note["bp_onset"] >= .55):
                continue
            if any(abs(note["start"] - n["start"]) <= .065 and abs(note["pan"] - n["pan"]) <= .40
                   for n in by_pitch[note["pitch"] - 12]):
                continue
            if not _blocked_attack(note, lead, spec, side):
                lead.append({**note, "recovered_by": f"stereo_bp_{side}"})
                count_bp += 1
        count_motif = len(_motivic_verify(lead, candidates, bars, clock, spec, side, zones))
    return sorted(lead, key=lambda n: (n["start"], n["pitch"])), count_bp, count_motif


def decompose_section_voices(events, spec, bars, clock, zones, *, allow_basic_pitch=True):
    artifacts = [n for n in events if n["family"] in NON_PITCHED_FAMILIES or n.get("percussive_artifact")]
    events = [n for n in events if n["family"] not in NON_PITCHED_FAMILIES and not n.get("percussive_artifact")]
    bass = [n for n in events if n["family"] == "bass"]
    foreground = [n for n in events if n["family"] in MELODIC_FAMILIES]
    piano_share = sum(n["family"] == "piano" for n in foreground) / max(1, len(foreground))
    guitar_share = sum(n["family"] == "guitar" for n in foreground) / max(1, len(foreground))
    meta = {"piano_share": piano_share, "guitar_share": guitar_share, "was_stereo_split": False}
    split = _split_foreground(foreground) if spec.has_stereo and len(foreground) >= 8 and piano_share < .70 else None
    if split is not None:
        side, lead, opposite, split_meta = split
        lead, bp, motif = _recover_stereo_lead(lead, opposite, events, spec, side, bars, clock, zones,
                                                split_meta["split_reason"] == "strum_vs_lead", allow_basic_pitch)
        meta.update(split_meta, mode=f"stereo_split_{side}", side=side, was_stereo_split=True,
                    bp_added=bp, motif_added=motif)
    else:
        if piano_share >= .70:
            mode, preferred = "unified_piano", "piano"
        elif guitar_share >= .65:
            mode, preferred = "unified_guitar", "guitar"
        elif foreground:
            mode, preferred = "unified_mixed", None
        else:
            mode, preferred = "sparse_pad", None
        meta.update(mode=mode, side=None)
        pitched = [n for n in events if n["family"] in MELODIC_FAMILIES | PAD_FAMILIES]
        lead, _ = extract_stream_skyline(pitched, spec=spec, preferred_family=preferred, zones=zones,
                                         bars=bars, clock=clock)
    selected = {(n["start"], n["pitch"]) for n in (*lead, *bass)}
    inner = [n for n in events if (n["start"], n["pitch"]) not in selected]
    return {"lead_voice": lead, "bass_voice": bass, "inner_voices": inner, "artifacts": artifacts,
            "stream_meta": meta}


def _section_zones(gate, section):
    """Join adjoining nonrest spans, leaving protected gaps out of the analysis."""
    section_id = section["section_id"]
    start, end = section["start_seconds"], section["end_seconds"]
    bounds = sorted((max(start, row["start_seconds"]), min(end, row["end_seconds"]))
                    for kind in ("allowed_onset_intervals", "ringout_intervals") for row in gate.get(kind, [])
                    if row["section_id"] == section_id)
    spans = []
    for left, right in bounds:
        if right <= left:
            continue
        if spans and left <= spans[-1]["end_seconds"] + 1.e-6:
            spans[-1]["end_seconds"] = max(right, spans[-1]["end_seconds"])
        else:
            spans.append({"start_seconds": left, "end_seconds": right})
    return spans


def _verified_attack(note, spec, section_meta):
    if note.get("percussive_artifact") or not spec.valid:
        return False
    if note.get("rescue_verified"):
        return True
    if note["family"] in PAD_FAMILIES and note.get("recovered_by") != "repeated_inner_line":
        return False
    side = section_meta.get("mode", "").removeprefix("stereo_split_")
    rise = note.get(f"rise_{side.lower()}", note["rise_dom"])
    if max(note["e_l"], note["e_r"]) < 1.e-5 or note["rel_e"] < .08:
        return False
    return (rise >= .30 or
            (len(note["views"]) >= 2 and spec.has_local_reattack(note["start"], note["pitch"], side)))


def _verified_marker(note, section_id):
    row = {"section_id": section_id, "start_seconds": note["start"]}
    if note.get("rescue_verified"):
        row["rescue_verified"] = True
    return row


def _sparse_measure_rescue(lead, inner, pool, bars, clock, gate, section):
    """Recover one attack per cluster when the adjacent phrase supports its pitch and slot."""
    if not bars or not (inner or pool):
        return [], []
    section_id = section["section_id"]
    markers = [_verified_marker(n, section_id) for n in lead if n["verified_attack"]]
    projected = _reopen_verified_leads(gate, clock.project, markers)
    allowed = [row for row in projected["allowed_onset_intervals"] if row["section_id"] == section_id]
    rests = [row for row in gate["rest_intervals"] if row["section_id"] == section_id]
    first = [bar["start_tick"] for bar in bars]
    occupied = {}
    bar_leads = defaultdict(list)
    for note in lead:
        zone = next((row for row in allowed if in_intervals(note["start"], [row])), None)
        if zone is None:
            continue
        slot = nearest_onset_slot(clock, note["start"], bars, zone, first)
        if slot is not None and slot not in occupied:
            i = bisect_right(first, slot) - 1
            stop = min(section["end_tick"], next((r["start_tick"] for r in rests if r["start_tick"] >= slot),
                                                 section["end_tick"]))
            if stop - slot >= 120:
                occupied[slot] = note
                bar_leads[i].append((slot - first[i], note))
    sparse = set()
    for i, bar in enumerate(bars):
        start, end = bar["start_tick"], bar["end_tick"]
        if (len(bar_leads[i]) <= 1 and any(zone["start_tick"] < end and zone["end_tick"] > start for zone in allowed)
                and not any(slot < start and clock.tick(n["end"]) >= end for slot, n in occupied.items())):
            sparse.add(i)

    verified, considered = [], []
    regular_times = sorted(n["start"] for n in lead)
    proposals = defaultdict(list)
    for group in _onset_clusters([*[n for n in inner if n["family"] in PAD_FAMILIES], *pool]):
        start = group[0]["start"]
        if bisect_left(regular_times, start - .055) < bisect_right(regular_times, start + .055):
            continue
        ranked = []
        for note in group:
            seconds = note["start"]
            if (note.get("acoustic_source") != "other" or note.get("percussive_artifact")
                    or (note.get("drum_band_share") or 0.) >= .55 or in_intervals(seconds, rests)
                    or note["pitch"] < 58 or note["rel_e"] < .14
                    or (note["rise_dom"] < .30 and note.get("rescue_reason") != "near_threshold_side")):
                continue
            raw_slot = nearest_onset_slot(clock, seconds, bars, section, first)
            if raw_slot is None:
                continue
            i = bisect_right(first, raw_slot) - 1
            if i not in sparse or raw_slot in occupied:
                continue
            relative = raw_slot - first[i]
            pitch = note["pitch"]
            references = [(tick, ref) for neighbor in (i - 2, i - 1, i + 1, i + 2)
                          if 0 <= neighbor < len(bars)
                          and bars[neighbor]["end_tick"] - first[neighbor] == bars[i]["end_tick"] - first[i]
                          for tick, ref in bar_leads[neighbor] if ref["verified_attack"]
                          and abs(ref["pitch"] - pitch) <= 3]
            matches = [(tick, ref) for tick, ref in references if abs(tick - relative) <= 120]
            if not matches:
                continue
            alignment = min(.31 * abs(ref["pitch"] - pitch) + .22 * abs(tick - relative) / 120
                            for tick, ref in matches)
            local_notes = bar_leads[i]
            continuity = min((abs(n["pitch"] - pitch) for _, n in local_notes), default=0)
            score = (.95 - alignment + .14 * min(3, len(matches)) + .30 * note["rise_dom"]
                     + .28 * note["rel_e"] + .08 * min(2, _other_votes(note))
                     - .095 * min(8, continuity))
            ranked.append((score, note, raw_slot, i))
        if ranked:
            choice = max(ranked, key=lambda row: (row[0], -row[1]["start"], row[1]["pitch"]))
            proposals[choice[3]].append(choice)
    for i in sorted(sparse):
        count = 0
        for _, note, slot, _ in sorted(proposals[i], key=lambda row: (-row[0], row[2], row[1]["pitch"])):
            if slot in occupied:
                continue
            occupied[slot] = note
            verified.append({**note, "rescue_verified": True,
                             "rescue_reason": note.get("rescue_reason") or "adjacent_measure_pad_attack"})
            count += 1
            if count == 3:
                break
        considered.append({"start_tick": first[i], "regular_attacks": len(bar_leads[i]), "rescued_attacks": count})
    return verified, considered


def analyze_sections(bindings, sections, gate, clock, *, cache_dir=None, allow_basic_pitch=True,
                     expected_cache_sha256=None):
    """Return song-clock v3 evidence, or None when the legacy acoustic path must run."""
    payload = load_ymt3_cache(bindings, cache_dir, expected_sha256=expected_cache_sha256)
    other = bindings.get("other")
    if not other or not other.get("path") or not checked_path(other["path"]).is_file():
        return None
    bp_available = allow_basic_pitch and basic_pitch_available()
    if payload is None and not (bp_available and sf.info(checked_path(other["path"])).channels >= 2):
        return None
    backend = "polyphonic_v3_ymt3" if payload else "polyphonic_v3_basic_pitch"
    result = dict(version=3, voice_policy_version="3.1", source_backend=backend, section_status={}, stream_meta={},
                  lead_voice=[], bass_voice=[], inner_voices=[], artifacts=[], verified_lead_attacks=[],
                  cache_key=payload["key"] if payload else None,
                  cache_sha256=payload["cache_sha256"] if payload else None)
    observations = sorted(song_observations(payload, bindings), key=lambda n: n["start"]) if payload else []
    times = [n["start"] for n in observations]
    bars = sorted(clock.project["timing"].get("measure_timeline", []), key=lambda bar: bar["start_tick"])
    onset_zones = defaultdict(list)
    for zone in gate.get("allowed_onset_intervals", []):
        onset_zones[zone["section_id"]].append(zone)
    sequence = 0
    for section in sections:
        section_id = section["section_id"]
        start, end = section["start_seconds"], section["end_seconds"]
        if end <= start:
            result["section_status"][section_id] = "no_evidence"
            continue
        zones = _section_zones(gate, section)
        if not zones:
            result["section_status"][section_id] = "analyzed_empty"
            result["stream_meta"][section_id] = {"mode": "rest", "was_stereo_split": False}
            continue
        raw = observations[bisect_left(times, start):bisect_left(times, end)]
        raw = [n for n in raw if in_intervals(n["start"], zones)]
        acoustics = _SectionAcoustics(other, bindings.get("accompaniment"), raw, start, end, bindings.get("drums"))
        spec = acoustics.primary
        if not acoustics.valid:
            result["section_status"][section_id] = "no_evidence"
            continue
        if payload:
            raw = [n for n in raw if acoustics.at(n["start"]).covers(n["start"])]
        else:
            raw = [n for side in ("L", "R") for n in run_stereo_bp_section(spec, side)
                   if n["bp_onset"] >= .42 and n["rise_dom"] >= .32 and n["rel_e"] >= .08
                   and in_intervals(n["start"], zones)]
        events, rescue_pool = build_clean_events(raw, acoustics, return_rescue_pool=True)
        events = [n for n in events if max(n["e_l"], n["e_r"]) >= 1.e-5]
        local_bars = [bar for bar in bars if bar["start_tick"] < section["end_tick"]
                      and bar["end_tick"] > section["start_tick"]]
        voices = decompose_section_voices(events, spec, local_bars, clock, zones,
                                          allow_basic_pitch=bool(payload and bp_available))
        meta = voices["stream_meta"]
        result["stream_meta"][section_id] = meta
        lead = []
        for note in voices["lead_voice"]:
            verified = _verified_attack(note, acoustics.at(note["start"]), meta)
            if verified or in_intervals(note["start"], onset_zones[section_id]):
                lead.append({**note, "verified_attack": verified})
            else:
                voices["inner_voices"].append(note)
        if not meta["was_stereo_split"]:
            rescued, sparse = _sparse_measure_rescue(lead, voices["inner_voices"], rescue_pool,
                                                     local_bars, clock, gate, section)
            meta["sparse_measures"] = sparse
            promoted = {(n["start"], n["pitch"]) for n in rescued}
            lead.extend({**n, "verified_attack": _verified_attack(n, acoustics.at(n["start"]), meta)} for n in rescued)
            voices["inner_voices"] = [n for n in voices["inner_voices"] if (n["start"], n["pitch"]) not in promoted]
        voices["lead_voice"] = lead
        result["section_status"][section_id] = "analyzed_active" if voices["lead_voice"] else "analyzed_empty"
        events_by_voice = [(n, voice) for voice in ("lead_voice", "bass_voice", "inner_voices", "artifacts")
                           for n in voices[voice]]
        for event, voice in sorted(events_by_voice, key=lambda item: (item[0]["start"], item[0]["pitch"], item[1])):
            zone_end = next(zone["end_seconds"] for zone in zones
                            if zone["start_seconds"] <= event["start"] < zone["end_seconds"])
            event = {**event, "end": min(event["end"], zone_end)}
            if event["end"] <= event["start"]:
                continue
            sequence += 1
            row = PolyphonicNoteEvent.from_observation(f"poly_v3_{sequence:05}", event).to_dict()
            row.update(section_id=section_id, section=section["kind"], stream_mode=meta["mode"])
            if voice == "lead_voice":
                row["verified_attack"] = event["verified_attack"]
                if row["verified_attack"]:
                    result["verified_lead_attacks"].append(_verified_marker(event, section_id))
            result[voice].append(row)
    return result
