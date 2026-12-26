"""从已验收的演奏时轴生成钢琴伴奏。只改钢琴候选，不回写输入工程。"""
from __future__ import annotations

from accompaniment_policy import (has_motifs, MOTIF_FIELDS, active, enabled, lead_priority, verified_motif,
                                  uses_precise_plan, uses_shared_plan, uses_transcribed_strum)
from instrumental_entry_gate import lead_window
from bisect import bisect_right
from collections import defaultdict
from dataclasses import asdict, dataclass
from itertools import groupby
from math import floor

from instrumental_onset_grid import nearest_onset_slot
from piano_v2_fingering import FingeringError, solve_fingering
from piano_v2_form import main_vocals, plan_form, velocities
from piano_v2_patterns import GRID, first_slot, load_patterns, phase_origin, realize_bar, silent
from piano_v2_pedal import plan_pedal
from piano_v2_validate import validate_playability
from piano_v2_voicing import (bass_line, bass_pc, fits_right, inversions, left_pitch, melody_octaves,
                              pitch_classes, priority, right_pitches, vocal_overlap, voice_leading)

PROFILE = "standard_easy"
REPAIRS = ("inversion", "inner_octave", "redistribute", "omit_duplicate_or_fifth",
           "early_release", "thin_secondary", "roll_chord", "simplify_bar")


@dataclass
class PianoArrangement:
    song: str
    binding: dict
    score_end_tick: int
    notes: list
    pedal: list
    form_plan: dict
    validation_report: dict
    fallback_log: list
    source_decisions: list
    profile: str = PROFILE
    version: int = 2

    @property
    def piano_original_v38(self):
        return self.form_plan.get('piano_original_v38')

    def to_dict(self):
        return asdict(self)


def _contains(rows, tick, sid=None):
    return next((r for r in rows if r["start_tick"] <= tick < r["end_tick"]
                 and (sid is None or r.get("section_id", sid) == sid)), None)


def _blocked(gate, tick):
    return any(_contains(gate.get(key, []), tick) for key in ("rest_intervals", "ringout_intervals"))


def _texture(gate, t, sid):
    return (not _blocked(gate, t) and not _contains(gate.get("lead_opened_intervals", []), t, sid)
            and _contains(gate.get("texture_onset_intervals", gate.get("allowed_onset_intervals", [])), t, sid))


def _note(chord, bar, sid, hand, role, pitch, tick, end, velocity, **extra):
    return dict(hand=hand, voice_role=role, role=role, pitch_midi=pitch, on_tick=tick,
                key_up_tick=end, written_end_tick=end, velocity=velocity,
                chord_id=chord["chord_id"] if chord else None, section_id=sid,
                measure=bar["measure"], melody_accent=False, **extra)


def _vocal_part(source, plan, bass, shapes, vocals):
    notes = []
    for bar, b, harmony in zip(source.actual_measure_timeline, plan["bar_assignments"],
                               source.harmony_v2["measures"], strict=True):
        if b["vocal_ticks"] < GRID:
            continue
        if b.get('source_channel'):
            continue
        pattern = load_patterns()[b["pattern_id"]]
        # The pickup has an execution index but no printed bar number. Count
        # four-bar accompaniment accents from the first complete bar.
        pattern_bar = bar
        if (has_motifs(source.binding) and source.actual_measure_timeline[0].get("pickup")
                and not bar.get("pickup")):
            pattern_bar = dict(bar, number=bar["number"] - 1)
        modern = uses_shared_plan(source.binding.get('accompaniment_policy_version'))
        actions = realize_bar(pattern_bar, harmony["events"], pattern, thin=b["thin"], bpm=plan["bpm"],
                              progressive=modern)
        singing = [n for n in vocals if n["start_tick"] < b["end_tick"]
                   and n["start_tick"] + n["duration_ticks"] > b["start_tick"]]
        for action in actions:
            t, end = action["on_tick"], action["written_end_tick"]
            if _contains(source.sections, t) or _blocked(source.gate, t):
                continue
            end = min([end] + [s["start_tick"] for s in source.sections if s["start_tick"] > t])
            if end < t + GRID:
                continue
            c = action["chord"]
            key, token, hand = c["chord_id"], action["token"], action["hand"]
            if hand == "left":
                pitch = left_pitch(token, c, bass[key])
                if pitch > shapes[key][0] - 3:
                    pitch -= 12
                pitches = (pitch,)
                role = "bass" if token == "B" else "bass_motion"
            else:
                active = [n["pitch_midi"] for n in singing if n["start_tick"] <= t <
                          n["start_tick"] + n["duration_ticks"]]
                pitches = right_pitches(token, c, shapes[key], active, thin=b["thin"])
                if modern and active:
                    safe = [p for p in pitches if all(abs(p-v)>1 for v in active)]
                    if not safe:
                        safe = sorted((p for p in range(55,77) if p%12 in pitch_classes(c)
                                       and all(abs(p-v)>1 for v in active)),key=lambda p:abs(p-pitches[0]))[:1]
                    pitches = tuple(safe) or pitches[:1]
                role = "accompaniment"
            levels = velocities(b, len(pitches), bass=hand == "left", strong=action["strong"])
            for p, v in zip(pitches, levels):
                notes.append(_note(c, b, b["section_id"], hand, role, p, t, end, v,
                                   pattern_id=pattern.id, token=token, strong=action["strong"]))
    return notes


def _strums(source, section, chords, bars, bass, shapes):
    """按原动作逐个映射。上扫只取轻双音，换和弦时无论方向都要给出低音。"""
    rows = source.instrumental_arrangement_v2["strum_groups"]
    sid = section["section_id"]
    strokes = [r for r in rows if r.get("direction") and section["start_tick"] <= r["start_tick"] < section["end_tick"]]
    if len(strokes) != section["strum_count"]:
        raise ValueError(f"{sid} 纯扫弦动作数与原记录不符")
    notes, previous = [], None
    for r in sorted(strokes, key=lambda row: row["start_tick"]):
        t, direction = r["start_tick"], r["direction"]
        c = _contains(chords, t)
        if not c or not _texture(source.gate, t, sid):
            raise ValueError(f"{sid} 第 {t} tick 的原扫弦没有合法起音窗")
        key = c["chord_id"]
        b = bars[c["measure"] - 1]
        strong = direction == "down" and (t - b["start_tick"]) % 960 == 0
        end = min(t + r["action_span_ticks"], c["end_tick"], section["end_tick"])
        release = min(end, round(source.clock.tick(source.clock.seconds(t) + (.29 if direction == "down" else .17))))
        first = len(notes)
        pitches = right_pitches("T" if direction == "down" else "D", c, shapes[key])
        levels = velocities(b, len(pitches), sweep=direction, strong=strong)
        meta = dict(sweep=direction, source_id=r["id"], strong=strong)
        if uses_transcribed_strum(getattr(source,'binding',{}).get('accompaniment_policy_version')):
            if (r['section_id']!=sid or r['chord_id']!=key or end-t!=r['action_span_ticks']
                    or source.binding['effective_gate_digest']!=r['effective_gate_digest']):
                raise ValueError('钢琴扫弦与吉他动作或有效门控不符')
            meta.update(action_span_ticks=end-t,effective_gate_digest=r['effective_gate_digest'])
        for p, v in zip(pitches, levels):
            notes.append(_note(c, b, sid, "right", "strum", p, t, end, v, **meta))
        if key != previous or strong:
            notes.append(_note(c, b, sid, "left", "bass", bass[key], t, end, 65 if strong else 57, **meta))
        for n in notes[first:]:
            n["key_up_tick"] = release
        previous = key
    return notes


def _lead_rows(source, section, chords, decisions, *, keep=None):
    """从多音分析的主音事件取原音高，沿用已核对的重音。保留被同格筛选的来源。"""
    sid, gate, clock = section["section_id"], source.gate, source.clock
    arr = source.instrumental_arrangement_v2
    bars = source.actual_measure_timeline
    starts = [b["start_tick"] for b in bars]
    ref = {n["polyphonic_event_id"]: n for n in arr.get("pre_classification_leads", [])
           if n.get("polyphonic_event_id") and n["section_id"] == sid}
    evidence = arr["replay"]["evidence"]["melody"]
    aligned = {n["polyphonic_event_id"]: n for n in evidence.get("notes", ()) if n.get("polyphonic_event_id")}
    rows = [r for r in source.polyphonic_ir.get("lead_voice", []) if r["section_id"] == sid]
    if not rows:
        rows = [dict(n, event_id=n["polyphonic_event_id"], start_seconds=n["source_start_seconds"],
                     end_seconds=n["source_end_seconds"]) for n in aligned.values() if n["section_id"] == sid]
    slots = {}
    modern = source.polyphonic_ir.get("voice_policy_version") == "3.3"
    precise = uses_precise_plan(source.binding.get('accompaniment_policy_version'))
    if precise:
        from accompaniment_plan_v39 import lead_onset
    for r in sorted(rows, key=lambda n: n["start_seconds"]):
        eid, sec = r["event_id"], r["start_seconds"]
        verified = bool(r.get("verified_attack", aligned.get(eid, {}).get("verified_attack")))
        accent = bool(ref.get(eid, {}).get("melody_accent") or r.get("melody_accent"))
        info = dict(section_id=sid, source_id=eid, melody_accent=accent)
        if modern:
            info.update({k:r[k] for k in MOTIF_FIELDS if k in r})
        allowed = next((g for g in gate["allowed_onset_intervals"] if not g.get("motif_id") and g.get("section_id", sid) == sid
                        and g.get("start_seconds", clock.seconds(g["start_tick"])) <= sec
                        < g.get("end_seconds", clock.seconds(g["end_tick"]))), None)
        if modern and verified_motif(r):
            allowed = lead_window(gate["allowed_onset_intervals"],r,sec)
        if 'timeline_v38' in gate:
            voice = source.accompaniment_v38['plan']['voice']
            fill = any(eid in s.get('fill_refs',()) for s in source.pure_strum_sections)
            if not fill and any(n['kind']=='wordless_vocal' and n['start_tick']<=clock.tick(sec)<n['end_tick'] for n in voice):
                decisions.append(dict(info,reason='vocal_protection'))
                continue
        if not allowed:
            decisions.append(dict(info, reason="outside_gate"))
            continue
        t = (lead_onset(gate,clock,bars,section,r,verified=verified,starts=starts) if precise else
             nearest_onset_slot(clock,sec,bars,allowed,starts))
        opened = gate.get("lead_opened_intervals", ())
        if (t is None or not section["start_tick"] <= t < section["end_tick"] or _blocked(gate, t)
                or (not precise and modern and verified_motif(r) and abs(clock.tick(sec)-t) > GRID/2 + 1.e-6)
                or (not verified and (_contains(opened, t, sid) or any(
                    g.get("section_id", sid) == sid and g.get("start_seconds", float("inf")) <= sec
                    < g.get("end_seconds", 0) for g in opened)))):
            decisions.append(dict(info, reason="no_verified_slot"))
            continue
        if keep is not None and not keep(r,t,verified):
            decisions.append(dict(info,reason='source_replacement',tick=t))
            continue
        chord = _contains(chords, t)
        limit = min([section["end_tick"], source.score_end_tick] +
                    [g["start_tick"] for g in gate["rest_intervals"] if g["start_tick"] > t])
        if t + GRID > limit or (chord and chord["end_tick"] - chord["start_tick"] < GRID
                                and not (modern and verified_motif(r))):
            decisions.append(dict(info, reason="short_window", tick=t))
            continue
        duration = max(1, round((clock.tick(r["end_seconds"]) - t) / GRID))
        end = min(t + GRID * duration, limit)
        score = (accent, verified, eid in ref, aligned.get(eid, {}).get("voice_weight", r.get("rel_e", 0)),
                 -abs(t - clock.tick(sec)))
        if modern:
            score = (lead_priority(r), *score)
        row = dict(info, source_pitch_midi=r["pitch_midi"], source_start_seconds=sec, verified_attack=verified,
                   on_tick=t, written_end_tick=end, measure=bisect_right(starts, t))
        if t in slots:
            loser = slots[t][1] if score > slots[t][0] else row
            decisions.append(dict(section_id=sid, source_id=loser["source_id"], tick=t,
                                  reason="same_slot", melody_accent=loser["melody_accent"]))
            if loser is row:
                continue
        slots[t] = score, row
    result = _pace_leads([v[1] for _, v in sorted(slots.items())], clock, decisions)
    for row, nxt in zip(result, result[1:]):
        row["written_end_tick"] = min(row["written_end_tick"], nxt["on_tick"])
    return result


def _pace_leads(rows, clock, decisions):
    """保持每个原作重音。密集处优先省略短促的同音填充，再考虑非重拍装饰。"""
    kept = []
    for row in rows:
        kept.append(row)
        now = clock.seconds(row["on_tick"])
        for window, limit in ((1., 6), (2., 10)):
            if len(kept) <= limit or now - clock.seconds(kept[-limit - 1]["on_tick"]) >= window - 1e-9:
                continue
            recent = kept[-limit - 1:]

            def value(i):
                n = recent[i]
                repeated = any(0 <= j < len(recent) and
                               recent[j]["source_pitch_midi"] == n["source_pitch_midi"] for j in (i - 1, i + 1))
                return (not repeated, n["verified_attack"], n["written_end_tick"] - n["on_tick"],
                        n["on_tick"] % 240 == 0, i)

            options = [i for i, n in enumerate(recent) if not n["melody_accent"] and not verified_motif(n)]
            if options:
                victim = recent[min(options, key=value)]
                kept.remove(victim)
                decisions.append(dict(victim, reason="dense_ornament"))
                if victim is row:
                    break
    return kept


def _waltz_size(source, section, bar, b, notes):
    a, z = bar["start_tick"], bar["end_tick"]
    if (z-a != 1440 or bar.get("pickup") or phase_origin(bar) != a
            or section["start_tick"] > a or section["end_tick"] < z
            or any(not _texture(source.gate, t, section["section_id"]) for t in (a, a+480, a+960))
            or any(r["start_tick"] < z and a < r["end_tick"] for key in
                   ("rest_intervals", "ringout_intervals", "lead_opened_intervals")
                   for r in source.gate.get(key, ()))):
        return 1
    attacks = {n["on_tick"] for n in notes if n["hand"] == "right" and a <= n["on_tick"] < z}
    return 3 if b["bpm"] <= 135 and len(attacks) < 7 else 2


def _motion_pitches(chord, base, token, notes, t, end):
    pcs = pitch_classes(chord)
    target = left_pitch(token, chord, base) % 12
    ceiling = min([55 if token == "F" else 59] + [n["pitch_midi"]-3 for n in notes
                  if n["hand"] == "right" and n["on_tick"] < end and t < n["key_up_tick"]])
    options = [p for p in range(43 if token == "F" else 48, ceiling+1)
               if p > base and p % 12 in pcs and (p >= 48 or p-base >= 7)
               and (token != "F" or p % 12 != base % 12)]
    return sorted(options, key=lambda p: (p % 12 != target, p < 48, abs(p-base-9), p))


def _instrument(source, section, chords, bars, bass, decisions, *, keep=None):
    sid, gate = section["section_id"], source.gate
    rows = _lead_rows(source, section, chords, decisions,keep=keep)
    notes = []
    version = source.polyphonic_ir.get("voice_policy_version", "3.1")
    octaves = melody_octaves(rows, source.clock, voice_policy_version=version,
                                               precise=uses_precise_plan(source.binding.get('accompaniment_policy_version')))
    for i, (row, pitch) in enumerate(zip(rows, octaves)):
        t, end, accent = row["on_tick"], row["written_end_tick"], row["melody_accent"]
        b = bars[row["measure"] - 1]
        chord = _contains(chords, t)
        level = velocities(b, 1, melody=True, accent=accent)[0]
        # 尾奏逐步放轻。重音和普通主音各自保持在规定层内。
        if section["kind"] == "outro":
            level = max(82 if accent else 68, level - round(10 * i / max(1, len(rows) - 1)))
        melody = _note(chord, b, sid, "right", "melody", pitch, t, end, level)
        melody.update(row)
        notes.append(melody)
        gap = source.clock.seconds(t) - source.clock.seconds(rows[i-1]["on_tick"]) if i else 1.
        if (not chord or not _texture(gate, t, sid) or end - t < 2 * GRID or gap < .19
                or (verified_motif(row) and row["motif_role"] == "intra_beat_turn")
                or source.clock.seconds(end) - source.clock.seconds(t) < .22
                or chord["end_tick"] - t < GRID
                or not (accent or t == chord["start_tick"])):
            continue
        # 只在主音落键时补内声，不在长音中途要求右手再移动。
        candidates = [q for pc in priority(chord) for q in range(max(55, pitch - 7), pitch - 2)
                      if q % 12 == pc and fits_right((q, pitch))]
        if candidates:
            notes.append(_note(chord, b, sid, "right", "inner", candidates[0], t,
                               min(end, chord["end_tick"]), level - 14, strong=accent))
    # 每个正式和声窗在有织体活动的第一个可写位置补低音。
    for chord in chords:
        a = max(chord["start_tick"], section["start_tick"])
        z = min(chord["end_tick"], section["end_tick"])
        if z - a < GRID:
            continue
        bar = source.actual_measure_timeline[chord["measure"] - 1]
        b = bars[chord["measure"] - 1]
        slots = [t for t in range(first_slot(bar, a), z - GRID + 1, GRID) if _texture(gate, t, sid)
                 and not any(t < r["start_tick"] < t + GRID for r in gate["rest_intervals"])]
        if not slots:
            continue
        pulse = 720 if b["meter"] == "6/8" else 960
        starts = [slots[0]]
        if (b["meter"] == "3/4" and enabled(source.binding)
                and active(source.polyphonic_ir, source.pure_strum_sections, gate, sid, slots[0])):
            origin = phase_origin(bar)
            size = _waltz_size(source, section, bar, b, notes)
            tokens = {slots[0]: "B"}
            for offset, token in ((480, "F"), (960, "O")) if size == 3 else ((960, "F"),) if size == 2 else ():
                tick = origin + offset
                if tick in slots and tick > slots[0]:
                    tokens[tick] = token
            base = bass[chord["chord_id"]]
            group = []
            for t, token in sorted(tokens.items()):
                limit = min([z] + [r["start_tick"] for r in gate.get("rest_intervals", ()) if r["start_tick"] > t])
                if limit <= t:
                    continue
                anchor = token == "B"
                pitches = [base] if anchor else _motion_pitches(chord, base, token, notes, t, limit)
                if not pitches:
                    continue
                if group:
                    group[-1]["key_up_tick"] = group[-1]["written_end_tick"] = min(group[-1]["written_end_tick"], t)
                group.append(_note(chord, b, sid, "left", "bass" if anchor else "bass_motion",
                                   pitches[0], t, limit, velocities(b, 1, bass=True, strong=anchor)[0],
                                   strong=anchor, waltz=token))
            notes.extend(group)
            continue
        if b["meter"] != "3/4":
            starts.extend(t for t in slots if t - slots[0] >= pulse and (t - phase_origin(bar)) % pulse == 0)
        for j, t in enumerate(starts):
            anchor = j % 2 == 0
            p = left_pitch("B" if anchor else "F", chord, bass[chord["chord_id"]])
            if p > 52:
                p -= 12
            level = velocities(b, 1, bass=True, strong=anchor)[0]
            notes.append(_note(chord, b, sid, "left", "bass" if anchor else "bass_motion", p, t,
                               starts[j + 1] if j + 1 < len(starts) else z, level, strong=anchor))
    return notes


def _order(n):
    return n["on_tick"], n["hand"], n["pitch_midi"]


def _articulate(notes, source):
    """先按实际秒轴预留回弹和换位时间。记谱终点独立于实按终点。"""
    clock = source.clock
    for hand in ("left", "right"):
        groups = [(t, list(group)) for t, group in groupby(
            (n for n in notes if n["hand"] == hand), key=lambda n: n["on_tick"])]
        for (t, current), (tick, following) in zip(groups, groups[1:]):
            available = clock.seconds(tick) - clock.seconds(t)
            # 先给旋律单独计算连奏时长，补入的内声不能改变这一时长。
            pitches = [n["pitch_midi"] for n in current if n["voice_role"] != "inner"]
            nxt = [n["pitch_midi"] for n in following if n["voice_role"] != "inner"]
            distance = abs(sum(pitches) / len(pitches) - sum(nxt) / len(nxt))
            gap = .052 if distance < 1.3 else .095 if distance <= 3 else .145 if distance <= 7 else .226
            if len(nxt) >= 3:
                gap += .05
            gap = min(gap, available * .63, max(0., available - .046))
            if set(pitches) & set(nxt):
                gap = max(.042, gap)
            release = max(t + 1, floor(clock.tick(clock.seconds(tick) - gap)))
            for n in current:
                n["key_up_tick"] = min(release, n["key_up_tick"])


def build_candidates(source):
    plan = plan_form(source)
    vocals = main_vocals(source)
    bars = plan["bar_assignments"]
    chords = [c for c in source.chords if not silent(c)]
    modern = uses_shared_plan(source.binding.get('accompaniment_policy_version'))
    precise = uses_precise_plan(source.binding.get('accompaniment_policy_version'))
    notes,decisions = [],[]
    if modern:
        from piano_original_v38 import material
        notes,decisions = material(source,plan)
        front = source.accompaniment_v38['plan'].get('foreground_phrases',())
    if precise:
        measured_onsets = {(n['on_tick'],n['pitch_midi']) for n in notes}
        resolved_foreground = {n['source_ref'] for phrase in front for n in phrase['events']
                              if any(p['source_id']==n['id'] for p in notes)}
        meter_starts = [b['start_tick'] for b in bars]
        from polyphonic_ir_v3 import NON_PITCHED_FAMILIES

        def routed(tick):
            return bars[bisect_right(meter_starts,tick)-1].get('source_channel') or _contains(front,tick)

        def keep_lead(event,tick,verified):
            if not routed(tick):
                return True
            family = event.get('family')
            independent = (verified_motif(event) or event.get('rescue_verified') or
                           verified and family not in (None,'guitar','piano','bass','other',*NON_PITCHED_FAMILIES))
            return (independent and (tick,event['pitch_midi']) not in measured_onsets
                    and 'lead_voice/'+event['event_id'] not in resolved_foreground)
    bass, shapes = bass_line(chords), voice_leading(chords, bars, vocals)
    notes.extend(_vocal_part(source, plan, bass, shapes, vocals))
    pure = {s["section_id"]: s for s in source.pure_strum_sections}
    for section in source.sections:
        sid = section["section_id"]
        if sid in pure:
            notes.extend(_strums(source, pure[sid], chords, bars, bass, shapes))
            fill_ids = set(pure[sid].get('fill_ids',()))
            if fill_ids:
                keep = {n['polyphonic_event_id'] for n in source.instrumental_arrangement_v2[
                    'pre_classification_leads'] if n['id'] in fill_ids}
                fills = _instrument(source,section,chords,bars,bass,decisions)
                notes.extend(n for n in fills if n['voice_role']=='melody' and n['source_id'] in keep)
        elif precise:
            for n in _instrument(source,section,chords,bars,bass,decisions,keep=keep_lead):
                if n['voice_role']=='melody' or not routed(n['on_tick']):
                    notes.append(n)
        elif modern and all(b.get('source_channel') for b in bars
                            if b['start_tick']<section['end_tick'] and section['start_tick']<b['end_tick']):
            # 这一整段已由实奏接管，不再生成中间模板低音和原有密集主奏。
            for r in source.polyphonic_ir['lead_voice']:
                if r['section_id']==sid:
                    tick = max(section['start_tick'],min(section['end_tick']-1,round(source.clock.tick(r['start_seconds']))))
                    decisions.append(dict(source_id=r['event_id'],reason='source_replacement',
                                          tick=tick,section_id=sid))
        else:
            for n in _instrument(source,section,chords,bars,bass,decisions):
                if modern:
                    b = bars[n['measure']-1]
                    if b.get('source_channel') or _contains(front,n['on_tick']):
                        if n.get('source_id'):
                            decisions.append(dict(source_id=n['source_id'],reason='source_replacement',
                                                  tick=n['on_tick'],section_id=sid))
                        continue
                notes.append(n)
    if 'timeline_v38' in source.gate:
        from accompaniment_plan_v38 import piano_allowed
        notes = [n for n in notes if piano_allowed(source.gate,n)]
    notes.sort(key=_order)
    for i, n in enumerate(notes, 1):
        n["id"] = f"pn_{i:06}"
        rests = [r["start_tick"] for r in source.gate["rest_intervals"]
                 if n["on_tick"] < r["start_tick"] < n["written_end_tick"]]
        if rests:
            n["key_up_tick"] = n["written_end_tick"] = min(rests)
    if not modern:
        _articulate(notes, source)
    return notes, plan, decisions


def _pedal_chords(source, bars):
    # 在器乐边界拆开同一和声，短踏板不侵入后续延音区。
    edges = sorted({s[k] for s in source.sections for k in ("start_tick", "end_tick")})
    pure = {s["section_id"] for s in source.pure_strum_sections}
    rows = []
    for c in source.chords:
        ticks = [c["start_tick"], *(t for t in edges if c["start_tick"] < t < c["end_tick"]), c["end_tick"]]
        for a, z in zip(ticks, ticks[1:]):
            section = _contains(source.sections, a)
            if section:
                style = "syncopated" if section["section_id"] in pure else "arpeggio"
            else:
                bar = bars[c['measure']-1]
                channel = bar.get('source_channel')
                style = ('syncopated' if channel=='guitar_strum' else 'arpeggio' if channel else
                         load_patterns()[bar['pattern_id']].pedal)
            # 长和声按大拍换踩，同一和弦跨小节也释放上一轮余音。
            meter = bars[c["measure"] - 1]["meter"]
            pulse = {"6/8": 720, "3/4": 1440}.get(meter, 960)
            split = style not in ("syncopated", "fast") and source.clock.seconds(z) - source.clock.seconds(a) > 2.
            step = pulse if split else z - a
            for t in range(a, z, step):
                rows.append(dict(c, start_tick=t, end_tick=min(z, t + step), texture=style, retake=True))
    return rows


def _previous(notes, tick, hand):
    prior = [n for n in notes if n["on_tick"] < tick and n["hand"] == hand]
    latest = max((n["on_tick"] for n in prior), default=-1)
    return [n for n in prior if n["on_tick"] == latest or n["key_up_tick"] >= tick]


def _optional(n):
    return n["voice_role"] not in ("bass", "melody") and not n.get("sweep")


def _repair(step, notes, error, source, chords):
    """一次只修改出错位置的候选。前几步保留发音数和节奏，最后两步才改变节奏骨架。"""
    tick, hand = error["tick"], error["hand"]
    current = [n for n in notes if n["on_tick"] == tick and (n["hand"] == hand or hand == "both")]
    if not current:
        return
    right = sorted((n for n in current if n["hand"] == "right"), key=lambda n: n["pitch_midi"])
    left = [n for n in current if n["hand"] == "left"]
    c = chords.get(current[0].get("chord_id"))
    previous = _previous(notes, tick, hand if hand != "both" else "right")
    target = sum(n["pitch_midi"] for n in previous) / len(previous) if previous else 65
    melody = next((n for n in right if n["voice_role"] == "melody"), None)
    optional = [n for n in current if _optional(n)]
    if step == 1 and c and right and not melody and len(right) > 1:
        pitches = tuple(n["pitch_midi"] for n in right)
        choices = [p for p in inversions(c, len(right)) if len(p) == len(right) and p != pitches]
        if choices:
            best = min(choices, key=lambda p: (abs(sum(p) / len(p) - target), p[-1] - p[0]))
            for n, p in zip(right, best):
                n["pitch_midi"] = p
    elif step == 2:
        for n in optional:
            p = n["pitch_midi"]
            lo, hi = (43, 54) if n["hand"] == "left" else (55, min(76, melody["pitch_midi"] - 1) if melody else 76)
            others = [m["pitch_midi"] for m in current if m is not n and m["hand"] == n["hand"]]
            choices = [q for q in (p - 12, p + 12) if lo <= q <= hi and q not in others]
            if choices:
                n["pitch_midi"] = min(choices, key=lambda q: abs(q - target))
                break
    elif step == 3:
        for n in optional:
            if n.get("sweep") or n["voice_role"] == "inner":
                continue
            dest = "left" if n["hand"] == "right" else "right"
            p = n["pitch_midi"]
            if dest == "left" and p > 57:
                p -= 12
            if dest == "right" and p < 55:
                p += 12
            # 不把新伴奏放进器乐独奏专用的起音窗。
            others = [m["pitch_midi"] for m in notes if m["hand"] == dest and m["on_tick"] <= tick < m["key_up_tick"]]
            if (p >= 48 and p not in others and (dest != "left" or p <= 57)
                    and (not others or max(others + [p]) - min(others + [p]) <= 9)):
                n.update(hand=dest, pitch_midi=p)
                break
    elif step == 4 and c:
        pcs = [n["pitch_midi"] % 12 for n in current]
        for n in optional:
            pc = n["pitch_midi"] % 12
            if len(current) > 1 and (pcs.count(pc) > 1 or pc == bass_pc(c) or (pc - c["root_pc"]) % 12 == 7):
                notes.remove(n)
                break
    elif step == 5:
        for h in (("left", "right") if hand == "both" else (hand,)):
            for n in _previous(notes, tick, h):
                start = n["on_tick"]
                # 保留实按的起音，余音由后续踏板规划负责。
                cutoff = min(tick - 1, round(source.clock.tick(source.clock.seconds(start) + .045)))
                n["key_up_tick"] = min(n["key_up_tick"], max(start + 1, cutoff))
    elif step == 6:
        weak = [n for n in optional + previous if _optional(n) and
                (n["voice_role"] in ("inner", "bass_motion") or not n.get("strong"))]
        if weak:
            notes.remove(min(weak, key=lambda n: (n["voice_role"] != "inner", n["velocity"])))
    elif step == 7 and len(right) > 1 and not melody and all(_optional(n) for n in right):
        split = tick + GRID
        bar = source.actual_measure_timeline[right[0]["measure"] - 1]
        if (split + GRID <= min(n["written_end_tick"] for n in right) and split + GRID <= bar["end_tick"]
                and (not c or split + GRID <= c["end_tick"]) and not _contains(source.sections, split)
                and not _blocked(source.gate, split)
                and not _contains(source.gate.get('lead_opened_intervals',[]),split)):
            for n in right[:-1]:
                n["key_up_tick"] = min(n["key_up_tick"], tick + GRID // 2)
            right[-1].update(on_tick=split, key_up_tick=max(split + 1, right[-1]["key_up_tick"]))
    elif step == 8:
        # 简化局部小节。纯扫弦保留每次动作，器乐主音只允许整八度移位。
        measure = current[0]["measure"]
        if melody:
            inners = [n for n in right + previous if n["voice_role"] == "inner"]
            if inners:
                for n in inners:
                    notes.remove(n)
            elif not verified_motif(melody):
                p = melody["pitch_midi"]
                melody["pitch_midi"] = min(range(60 + p % 12, 85, 12), key=lambda q: abs(q - target))
        elif right and right[0].get("sweep") and len(right) > 1:
            notes.remove(right[-1])
        elif left and all(n["voice_role"] == "bass" for n in left):
            for n in previous:
                if _optional(n):
                    notes.remove(n)
                elif n["pitch_midi"] % 12 == 0:
                    n["pitch_midi"] = 48 if n["pitch_midi"] == 36 else 36
        else:
            groups = defaultdict(list)
            for n in notes:
                if n["measure"] == measure and _optional(n):
                    groups[n["on_tick"], n["hand"]].append(n)
            for (t, h), group in groups.items():
                chord = chords.get(group[0]["chord_id"])
                anchor = min(group, key=lambda n: priority(chord).index(n["pitch_midi"] % 12)
                             if chord and n["pitch_midi"] % 12 in pitch_classes(chord) else 99)
                for n in group:
                    if n is not anchor or (t != (chord or {}).get("start_tick") and not n.get("strong")):
                        notes.remove(n)


def release_physical_keys(notes,clock,sections=None):
    """同一琴键即使换手重击也要回弹。演唱段保留原有奏法。"""
    previous = {}
    for n in sorted(notes,key=lambda x:x['on_tick']):
        pitch = n['pitch_midi']
        last = previous.get(pitch)
        if last and (sections is None or last['section_id'] in sections):
            limit = floor(clock.tick(clock.seconds(n['on_tick'])-.042))
            if limit<=last['on_tick']:
                raise ValueError('同键两次起音间隔不足以回弹')
            last['key_up_tick'] = min(last['key_up_tick'],limit)
        previous[pitch] = n


def _finger(notes, clock, source=None):
    if source is not None and uses_transcribed_strum(source.binding.get('accompaniment_policy_version')):
        release_physical_keys(notes,clock,{s['section_id'] for s in source.sections})
    return solve_fingering(notes, clock, profile=PROFILE, beam_width=128)


def _changes(original, revised):
    old, new = ({n["id"]: n for n in items} for items in (original, revised))
    return [dict(id=k, before=old.get(k), after=new.get(k))
            for k in sorted(old.keys() | new.keys()) if old.get(k) != new.get(k)]


def _alternatives(step, local, problem, source, chords):
    """在同一优先级内比较相邻几次起音，避免局部修复损伤主音。"""
    tick, hand = problem["tick"], problem["hand"]
    # 这两组落键的内声若妨碍连奏，先尝试删去内声，再重新判断是否需要提前松开主音。
    if step == 5 and hand == "right":
        pair = _previous(local, tick, hand) + [n for n in local if n["on_tick"] == tick and n["hand"] == hand]
        if any(n["voice_role"] == "inner" for n in pair):
            return
    trial = [dict(n) for n in local]
    _repair(step, trial, problem, source, chords)
    yield trial
    if hand != "right":
        return
    recent = [n for n in local if n["hand"] == hand and 0 <= tick - n["on_tick"] <= 960]
    leads = [n for n in recent if n["voice_role"] == "melody"][-4:]
    if not leads:
        return
    if step == 5:
        # 最后一个装饰音很短时，提前一拍松键，给手掌预留进位时间。
        for prev in reversed(leads[:-1]):
            t = prev["on_tick"]
            limit = round(source.clock.tick(source.clock.seconds(t) + .062))
            for n in trial:
                if n["hand"] == hand and n["on_tick"] == t:
                    n["key_up_tick"] = min(n["key_up_tick"], limit)
        yield trial
    if step == 6:
        inners = [n["id"] for n in reversed(recent) if n["voice_role"] == "inner"]
        if inners:
            for ident in inners:
                yield [dict(n) for n in local if n["id"] != ident]
            if len(inners) > 2:
                yield [dict(n) for n in local if n["id"] not in inners[:2]]
            stripped = [dict(n) for n in local if n["id"] not in inners]
            yield stripped
            _repair(5, stripped, problem, source, chords)
            yield stripped
        # 只选真正造成拥挤的短弱音，按来源编号保留删音记录。
        for weak in sorted(leads, key=lambda n: (n.get("verified_attack", False), -n["on_tick"])):
            if verified_motif(weak) or weak["melody_accent"] or weak["written_end_tick"] - weak["on_tick"] > 2 * GRID:
                continue
            yield [dict(n) for n in local if n["hand"] != hand or n["on_tick"] != weak["on_tick"]]
    if step == 8:
        for lead in reversed(leads):
            if verified_motif(lead):
                continue
            p = lead["pitch_midi"]
            for q in (p - 12, p + 12):
                if not 60 <= q <= 84:
                    continue
                yield [dict(n, pitch_midi=q) if n is lead else dict(n) for n in local
                       if n["voice_role"] != "inner" or n["on_tick"] != lead["on_tick"]]


def _latest_release(local, trial, clock, tick, source=None):
    """二分查找足够的最小松键提前量，防止长音被缩成很短的触键。"""
    old = {n["id"]: n["key_up_tick"] for n in local}
    moved = [(n, n["key_up_tick"]) for n in trial if n["key_up_tick"] < old[n["id"]]]
    if not moved:
        return

    def apply(offset):
        for n, start in moved:
            n["key_up_tick"] = min(old[n["id"]], start + offset)

    lo, hi = 0, max(old[n["id"]] - start for n, start in moved) + 1
    while hi - lo > 1:
        mid = (hi + lo) // 2
        apply(mid)
        try:
            _finger(trial, clock, source)
        except FingeringError as exc:
            if exc.tick <= tick:
                hi = mid
                continue
        lo = mid
    apply(lo)


def _fix(notes, problem, source, chords, log):
    # 独立试每个候选。失败的转位不会污染下一次尝试，也不会冒充一次成功修复。
    tick = problem["tick"]
    measure = max((n["measure"] for n in notes if n["on_tick"] <= tick), default=1)
    local = [n for n in notes if measure - 1 <= n["measure"] <= measure + 1]
    if not any(n["on_tick"] < tick and n["hand"] == problem["hand"] for n in local):
        local = sorted(local + [n for n in _previous(notes, tick, problem["hand"]) if n not in local], key=_order)
    attempts = []
    for step, name in enumerate(REPAIRS, 1):
        reason = "not_applicable"
        for trial in _alternatives(step, local, problem, source, chords):
            trial.sort(key=_order)
            diff = _changes(local, trial)
            if not diff:
                continue
            try:
                _finger(trial, source.clock, source)
            except FingeringError as exc:
                if exc.tick <= tick:
                    reason = exc.code
                    continue
            if step in (5, 6):
                _latest_release(local, trial, source.clock, tick, source)
                diff = _changes(local, trial)
                if not diff:
                    continue
            log.append(dict(problem=problem, measure=measure, step=step, action=name, attempts=attempts, changes=diff))
            replace = {n["id"] for n in local}
            return sorted([n for n in notes if n["id"] not in replace] + trial, key=_order)
        attempts.append([name, reason])
    context = [(n["on_tick"], n["pitch_midi"], n["voice_role"], n["melody_accent"]) for n in local
               if n["hand"] == problem["hand"] and abs(n["on_tick"] - tick) < 960]
    raise ValueError(f"第 {measure} 小节未找到可弹方案 {problem} {attempts} {context}")


def solve_candidates(source, notes, plan, decisions=()):
    if uses_shared_plan(source.binding.get('accompaniment_policy_version')):
        from piano_original_v38 import solve
        return solve(source,notes,plan,decisions)
    if enabled(source.binding) and any(n.get("waltz") for n in notes):
        return _solve_waltz(source, notes, plan, decisions)
    return _solve_original(source, notes, plan, decisions)


def _solve_original(source, notes, plan, decisions=()):
    """允许测试或调用方注入候选。全部段落仍需通过同一次连续全曲求解和独立验收。"""
    work = sorted((dict(n) for n in notes), key=_order)
    if len({n["id"] for n in work}) != len(work):
        raise ValueError("钢琴候选音符编号重复")
    log = []
    bars = plan["bar_assignments"]
    chords = {c["chord_id"]: c for c in source.chords if not silent(c)}
    pedal_chords = _pedal_chords(source, bars)
    dry = []
    seen = set()
    while True:
        try:
            played = _finger(work, source.clock, source)
        except FingeringError as exc:
            problem = dict(tick=exc.tick, hand=exc.hand, code=exc.code, detail=exc.detail)
        else:
            pedal = plan_pedal(played, pedal_chords, source.clock, gate=source.gate, rest_intervals=dry)
            report = validate_playability(played, source.clock, pedal=pedal, profile=PROFILE,
                                          chords=source.chords, gate=source.gate,
                                          actual_measure_timeline=source.actual_measure_timeline)
            if report["valid"]:
                break
            problem = report["errors"][0]
            if problem["code"] in {"BASS_BLEED", "LOW_CLUSTER", "LOW_INTERVAL", "PEDAL_CHANGE",
                                    "PEDAL_RETAKE", "PEDAL_MISS", "PEDAL_REST", "PEDAL_NC"}:
                tick = problem["tick"]
                c = _contains(pedal_chords, tick)
                if c and c not in dry:
                    dry.append(c)
                    log.append(dict(problem=problem, measure=c["measure"], step=5, action="local_dry",
                                    start_tick=c["start_tick"], end_tick=c["end_tick"]))
                    continue
        key = (problem["tick"], problem["hand"], problem["code"],
               tuple((n["id"], n["hand"], n["pitch_midi"], n["key_up_tick"]) for n in work
                     if abs(n["on_tick"] - problem["tick"]) <= 1920))
        if key in seen:
            raise ValueError(f"局部修复无法消除冲突 {problem}")
        seen.add(key)
        work = _fix(work, problem, source, chords, log)
    report["vocal_overlap"] = vocal_overlap(played, main_vocals(source), source.actual_measure_timeline)
    return PianoArrangement(source.song, dict(source.binding), source.score_end_tick, played, pedal, plan,
                            report, log, list(decisions))


def arrange_piano_v2(source):
    result = solve_candidates(source, *build_candidates(source))
    if 'timeline_v38' in source.gate:
        from accompaniment_plan_v38 import piano_allowed
        if any(not piano_allowed(source.gate,n) for n in result.notes):
            raise ValueError('钢琴调整后出现门控外起音')
    return result

def _rebuild_motion(work, measure, size, chords, source):
    """保留全部正式低音，按和声窗重算弱拍及实按上界。"""
    bar = source.actual_measure_timeline[measure-1]
    third = phase_origin(bar)+960
    result = [dict(n) for n in work if not (n["measure"] == measure and n.get("waltz") in ("F", "O"))]
    for n in result[:]:
        if n["measure"] != measure or n.get("waltz") != "B":
            continue
        chord = chords[n["chord_id"]]
        end = max(m["written_end_tick"] for m in work if m.get("waltz") and m["chord_id"] == n["chord_id"]
                  and m["measure"] == measure and m["section_id"] == n["section_id"])
        n.update(written_end_tick=end, key_up_tick=end)
        if size == 2 and n["on_tick"] < third < end and _texture(source.gate, third, n["section_id"]):
            pitches = _motion_pitches(chord, n["pitch_midi"], "F", result, third, end)
            if pitches:
                result.append(dict(n, id=n["id"]+"_F", on_tick=third, waltz="F", pitch_midi=pitches[0],
                                   voice_role="bass_motion", role="bass_motion", strong=False, velocity=n["velocity"]-8))
                n.update(written_end_tick=third, key_up_tick=third)
    return sorted(result, key=_order)


def _waltz_trial(source, work, bands, clear, dry):
    from piano_v2_pedal import check_bass_mud, simulate_sounding_spans
    trial = [dict(n) for n in work]
    for n in trial:
        if n.get("waltz"):
            n["key_up_tick"] = n["written_end_tick"]
    _articulate(trial, source)
    try:
        played = _finger(trial, source.clock, source)
    except FingeringError as exc:
        return dict(tick=exc.tick, hand=exc.hand, code=exc.code), None
    pedal = plan_pedal(played, bands, source.clock, gate=source.gate, rest_intervals=clear+dry)
    report = validate_playability(played, source.clock, pedal=pedal, profile=PROFILE, chords=source.chords,
                                  gate=source.gate, actual_measure_timeline=source.actual_measure_timeline)
    problems = list(report["errors"])
    for issue in check_bass_mud(simulate_sounding_spans(played, pedal, source.clock), source.chords):
        problems.append(dict(tick=round(source.clock.tick(issue["seconds"])), hand="left", code=issue["code"]))
    right = [n for n in played if n["hand"] == "right"]
    for n in played:
        if n.get("waltz"):
            for m in right:
                t = max(n["on_tick"], m["on_tick"])
                if t < min(n["key_up_tick"], m["key_up_tick"]) and m["pitch_midi"]-n["pitch_midi"] < 3:
                    problems.append(dict(tick=t, hand="both", code="INTERFERENCE"))
    return min(problems, key=lambda e: e["tick"], default=None), (played, pedal, report)


def _motion_options(source, work, problem, chords, bands, clear, dry):
    t = problem["tick"]
    group = sorted((n for n in work if n.get("waltz") and n["on_tick"]-480 <= t <= n["written_end_tick"]+480),
                   key=lambda n: abs(t-n["on_tick"]))
    for octave in (True, False):
        for n in group:
            if n["waltz"] == "B":
                continue
            base = next(m["pitch_midi"] for m in work if m.get("waltz") == "B"
                        and m["chord_id"] == n["chord_id"] and m["section_id"] == n["section_id"])
            for p in _motion_pitches(chords[n["chord_id"]], base, n["waltz"], work,
                                     n["on_tick"], n["written_end_tick"]):
                if p != n["pitch_midi"] and (p % 12 == n["pitch_midi"] % 12) == octave:
                    yield ("octave" if octave else "chord_tone",
                           [dict(m, pitch_midi=p) if m is n else m for m in work], clear, dry)
    band = _contains(bands, t)
    if band:
        yield "early_clear", work, clear+[dict(start_tick=max(0, t-GRID), end_tick=t+1)], dry
    for measure in dict.fromkeys(n["measure"] for n in group):
        for size in (2, 1):
            yield f"waltz_{size}", _rebuild_motion(work, measure, size, chords, source), clear, dry
    if band and band not in dry:
        yield "local_dry", work, clear, dry+[band]


def _solve_waltz(source, notes, plan, decisions):
    # 旧求解器只处理升级前的谱面，锁定其右手和其他段落，再换入三拍子左手。
    from dataclasses import replace
    original = replace(source, binding={})
    baseline = _solve_original(original, *build_candidates(original))
    motion = [dict(n, id="w_"+n["id"]) for n in notes if n.get("waltz")]
    windows = {(n["section_id"], n["chord_id"]) for n in motion}
    work = sorted(motion + [n for n in baseline.notes if n["hand"] != "left"
                            or (n["section_id"], n["chord_id"]) not in windows], key=_order)
    log = baseline.fallback_log
    chords = {c["chord_id"]: c for c in source.chords if not silent(c)}
    bands = _pedal_chords(source, plan["bar_assignments"])
    dry = [dict(start_tick=r["start_tick"], end_tick=r["end_tick"]) for r in log if r["action"] == "local_dry"]
    seen, clear = set(), []
    problem, result = _waltz_trial(source, work, bands, clear, dry)
    while problem:
        for name, candidate, cuts, muted in _motion_options(source, work, problem, chords, bands, clear, dry):
            state = (tuple((n["id"], n["pitch_midi"], n["written_end_tick"]) for n in candidate if n.get("waltz")),
                     tuple((r["start_tick"], r["end_tick"]) for r in cuts),
                     tuple((r["start_tick"], r["end_tick"]) for r in muted))
            if state in seen:
                continue
            seen.add(state)
            error, trial = _waltz_trial(source, candidate, bands, cuts, muted)
            if error and error["tick"] <= problem["tick"]:
                continue
            log.append(dict(action=name, problem=problem, changes=_changes(work, candidate)))
            work, clear, dry, problem, result = candidate, cuts, muted, error, trial
            break
        else:
            raise ValueError(f"器乐左手冲突未解决 {problem}")
    played, pedal, report = result
    report["vocal_overlap"] = vocal_overlap(played, main_vocals(source), source.actual_measure_timeline)
    return PianoArrangement(source.song, dict(source.binding), source.score_end_tick, played, pedal, plan,
                            report, log, list(decisions))
