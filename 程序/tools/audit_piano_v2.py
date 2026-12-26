"""完整账本回归。重新读回序列化成品，逐音重放并核验原始乐段门控。"""
from __future__ import annotations

from accompaniment_policy import uses_precise_plan, uses_shared_plan, uses_transcribed_strum, uses_v310_plan
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import combinations, groupby
import json
from math import dist

from accompaniment_analysis import CHORD_TYPES
from piano_v2_arrange import PianoArrangement, arrange_piano_v2
from piano_v2_fingering import contact
from piano_v2_pedal import check_bass_mud, simulate_sounding_spans
from piano_v2_source import ROOT, iter_song_sources
from piano_v2_validate import validate_playability


def _digest(obj):
    return sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                             allow_nan=False).encode()).hexdigest()


def _inputs(source):
    return dict(voice=_digest(source.accepted_vocal_project), guitar=_digest(source.instrumental_arrangement_v2),
                analysis=_digest(source.shared_analysis), chords=_digest(source.chords),
                measures=_digest(source.actual_measure_timeline))


def _metrics(notes, clock):
    semitones = mm = 0
    peaks = {}
    for hand in ("left", "right"):
        times, held = [], []
        peak, sustained, keys = 0, 0, 0
        rows = sorted((n for n in notes if n["hand"] == hand), key=lambda n: n["on_tick"])
        for tick, group in groupby(rows, key=lambda n: n["on_tick"]):
            held = [n for n in held if n["key_up_tick"] > tick] + list(group)
            keys = max(keys, len(held))
            for x, y in combinations(held, 2):
                semitones = max(semitones, abs(x["pitch_midi"] - y["pitch_midi"]))
                mm = max(mm, dist(contact(x), contact(y)))
            now = clock.seconds(tick)
            times = [t for t in times if now - t < 2. - 1e-9] + [now]
            peak = max(peak, sum(now - t < 1. - 1e-9 for t in times))
            sustained = max(sustained, len(times) / 2)
        peaks[hand] = dict(notes=len(rows), keys=keys, peak_1s=peak, peak_2s=sustained)
    return dict(hands=peaks, max_semitones=semitones, max_mm=round(mm, 4),
                peak_1s=max(p["peak_1s"] for p in peaks.values()),
                peak_2s=max(p["peak_2s"] for p in peaks.values()))


def _hits(rows, t, sid):
    return any(r.get("section_id", sid) == sid and r["start_tick"] <= t < r["end_tick"] for r in rows)


def gate_errors(source, spans):
    """从独立重放所得的发声终点检查休止，另查主奏专用窗、织体窗和纯扫弦动作。"""
    errors = []
    from accompaniment_policy import MOTIF_FIELDS, verified_motif
    from instrumental_entry_gate import lead_window
    gate = source.gate
    version = getattr(source,'binding',{}).get('accompaniment_policy_version')
    precise = uses_precise_plan(version)
    if uses_transcribed_strum(version):
        from piano_v2_stage import verify_strum_snapshot
        report = source.instrumental_arrangement_v2
        try:
            verify_strum_snapshot(source.binding,report if 'effective_gate' in report else vars(source),
                                  report['strum_groups'],spans)
        except ValueError as exc:
            errors.append(dict(reasons=[str(exc)]))
    pure = {s["section_id"] for s in source.pure_strum_sections}
    original = {r["event_id"]: r for r in source.polyphonic_ir["lead_voice"]}
    expected = {(r["start_tick"], r["direction"], r["id"])
                for r in source.instrumental_arrangement_v2["strum_groups"] if r.get("direction")
                and any(s["start_tick"] <= r["start_tick"] < s["end_tick"] for s in source.pure_strum_sections)}
    actual = set()
    for n in spans:
        t = n["on_tick"]
        section = next((s for s in source.sections if s["start_tick"] <= t < s["end_tick"]), None)
        sid = section["section_id"] if section else None
        failures = []
        if 'timeline_v38' in gate:
            from accompaniment_plan_v38 import piano_allowed
            if not piano_allowed(gate,n):
                failures.append('shared_gate')
        if any(t < r["end_tick"] and n["sound_end_tick"] > r["start_tick"] for r in gate["rest_intervals"]):
            failures.append("rest")
        if _hits(gate["ringout_intervals"], t, sid):
            failures.append("ringout")
        measured = uses_shared_plan(version) and n.get('origin')
        vocal_entry = False
        if measured:
            from piano_original_v38 import verify_source_lead, verify_source_note
            if not verify_source_note(source,n):
                failures.append('unbound_original')
            if precise and n.get('vocal_strum_entry'):
                from piano_original_v38 import vocal_strum_entry
                vocal_entry = (n['origin']=='guitar_strum' and sid==n['vocal_strum_entry']
                               and vocal_strum_entry(source,n['source_id'],t)==sid)
                if not vocal_entry:
                    failures.append('unbound_vocal_entry')
                elif n.get('section_id')!=sid:
                    failures.append('section_id')
            if (precise and (n.get('source_lead') or n.get('verified_lead_ref')
                    or _hits(gate.get('lead_opened_intervals',()),t,sid)) and not verify_source_lead(source,n)):
                failures.append('unbound_lead_only')
        if sid and not vocal_entry:
            if n["section_id"] != sid or not _hits(gate["allowed_onset_intervals"], t, sid):
                failures.append("allowed_onset")
            opened = _hits(gate.get("lead_opened_intervals", []), t, sid)
            if sid in pure and not (n['voice_role']=='melody' and any(
                    n['source_id'] in s.get('fill_refs',()) and sid==s['section_id']
                    for s in source.pure_strum_sections)):
                if n["voice_role"] not in ("strum", "bass") or not n.get("sweep"):
                    failures.append("invented_strum")
                elif n["hand"] == "right":
                    actual.add((t, n["sweep"], n["source_id"]))
            if measured:
                if not n.get('source_lead') and (opened or not _hits(gate['texture_onset_intervals'],t,sid)):
                    failures.append('texture')
            elif n["voice_role"] == "melody":
                r = original.get(n["source_id"])
                if (not r or r["section_id"] != sid or not 60 <= n["pitch_midi"] <= 84
                        or (n["pitch_midi"] - r["pitch_midi"]) % 12 or (opened and not r.get("verified_attack"))):
                    failures.append("lead")
                elif precise:
                    from accompaniment_plan_v39 import lead_onset
                    if (lead_onset(gate,source.clock,source.actual_measure_timeline,section,r,
                                   verified=bool(r.get('verified_attack')))!=t
                            or n.get('source_start_seconds')!=r['start_seconds']
                            or verified_motif(r) and (not verified_motif(n) or any(n.get(k)!=r[k] for k in MOTIF_FIELDS))):
                        failures.append('lead_seconds')
                elif verified_motif(r):
                    window = lead_window(gate["allowed_onset_intervals"], r, r["start_seconds"])
                    if (not window or not window["start_tick"] <= t < window["end_tick"]
                            or not verified_motif(n) or n.get("source_start_seconds") != r["start_seconds"]
                            or any(n.get(k) != r[k] for k in MOTIF_FIELDS)):
                        failures.append("motif_source")
                elif not any(g.get("section_id") == sid and g["start_seconds"] <= r["start_seconds"] < g["end_seconds"]
                             and g["start_tick"] <= t < g["end_tick"] for g in gate["allowed_onset_intervals"]):
                    failures.append("lead_seconds")
            elif opened or not _hits(gate.get("texture_onset_intervals", gate["allowed_onset_intervals"]), t, sid):
                failures.append("texture")
        elif not measured and n["voice_role"] in ("melody", "inner", "strum"):
            failures.append("outside_section")
        if failures:
            errors.append(dict(id=n["id"], tick=t, reasons=failures))
    if expected != actual:
        errors.append(dict(missing=sorted(expected - actual), extra=sorted(actual - expected)))
    return errors


def _vocal_stats(source, notes):
    # 重新从人声事件取不含延音续接、倚音和装饰音的主音，逐个比对右手最高新音。
    tops = defaultdict(int)
    for n in notes:
        if n["hand"] == "right":
            tops[n["on_tick"]] = max(tops[n["on_tick"]], n["pitch_midi"])
    longest = current = matches = total = 0
    for n in sorted(source.accepted_vocal_project["events"], key=lambda r: r["start_tick"]):
        if (n["pitch_midi"] is None or n.get("grace") or "stop" in n.get("ties", ())
                or n.get("role", "main") != "main"):
            continue
        total += 1
        same = tops[n["start_tick"]] == n["pitch_midi"]
        matches += same
        current = current + 1 if same else 0
        longest = max(longest, current)
    return dict(longest=longest, matches=matches, total=total)


def _music(source, arrangement):
    rows = arrangement.notes
    by_chord = {c["chord_id"]: c for c in source.chords}
    wrong_bass, velocity_errors, short_attacks, tone_errors, rhythm_errors = [], [], [], [], []
    unharmonized_leads = []
    version = source.binding.get('accompaniment_policy_version')
    shared = uses_shared_plan(version)
    fine = uses_v310_plan(version)
    from piano_original_v38 import source_note_grid, verify_source_note

    for n in rows:
        c = by_chord.get(n["chord_id"])
        t = n["on_tick"]
        bar = source.actual_measure_timeline[n["measure"] - 1]
        measured = shared and n.get('origin')
        verified = measured and verify_source_note(source,n)
        grid = source_note_grid(source,n) if fine and verified else 120
        if (not bar["start_tick"] <= t < bar["end_tick"] or (t - bar["start_tick"]) % grid
                or n["written_end_tick"] < t + grid):
            rhythm_errors.append(n["id"])
        if c and not c["start_tick"] <= t < c["end_tick"]:
            tone_errors.append(n["id"])
        if measured:
            if not verified:
                tone_errors.append(n['id'])
            continue
        if n["voice_role"] == "bass" and (not c or n["pitch_midi"] % 12 != c["bass_pc"]):
            wrong_bass.append(n["id"])
        if n["voice_role"] == "melody" and c is None:
            unharmonized_leads.append(t)
        if n["voice_role"] not in ("melody", "bass") and (not c or
                (n["pitch_midi"] - c["root_pc"]) % 12 not in CHORD_TYPES[c["quality"]]):
            tone_errors.append(n["id"])
        if c and c["end_tick"] - c["start_tick"] < 120:
            short_attacks.append(n["id"])
    for tick, group in groupby(rows, key=lambda n: n["on_tick"]):
        right = sorted((n for n in group if n["hand"] == "right"), key=lambda n: n["pitch_midi"])
        if len(right) > 1 and any(not 8 <= right[-1]["velocity"] - n["velocity"] <= 18 for n in right[:-1]):
            velocity_errors.append(tick)
    pure = []
    for s in source.pure_strum_sections:
        group = [n for n in rows if n["section_id"] == s["section_id"]]
        strokes = {n["on_tick"]: n["sweep"] for n in group if n.get("sweep")}
        pure.append(dict(section=s["section_id"], kind=s["kind"], original=s["strum_count"],
                         down=list(strokes.values()).count("down"), up=list(strokes.values()).count("up"),
                         bass=[(n["on_tick"], by_chord[n["chord_id"]]["sounding_name"], n["pitch_midi"])
                               for n in group if n["voice_role"] == "bass"]))
    leads = [n for n in rows if n["voice_role"] == "melody"]
    accents = {n["polyphonic_event_id"] for n in source.instrumental_arrangement_v2["pre_classification_leads"]
               if n.get("melody_accent") and n.get("polyphonic_event_id")
               and not any(s["section_id"] == n["section_id"] for s in source.pure_strum_sections)}
    kept = {n["source_id"] for n in leads if n["melody_accent"]}
    if uses_shared_plan(source.binding.get('accompaniment_policy_version')):
        # 只有来源落在实际接管区间或有主唱保护时，才从旧主奏重音清单中转出。
        plan = source.accompaniment_v38['plan']
        for r in arrangement.source_decisions:
            ref = next((n for n in source.polyphonic_ir['lead_voice'] if n['event_id']==r.get('source_id')),None)
            if not ref:
                continue
            tick = source.clock.tick(ref['start_seconds'])
            if r['reason']=='source_replacement':
                t = r['tick']
                if (any(b.get('source_channel') and b['start_tick']<=t<b['end_tick']
                        for b in arrangement.form_plan['bar_assignments']) or
                        any(f['start_tick']<=t<f['end_tick'] for f in plan['foreground_phrases'])):
                    accents.discard(ref['event_id'])
            elif r['reason']=='vocal_protection' and any(v['kind']=='wordless_vocal'
                    and v['start_tick']<=tick<v['end_tick'] for v in plan['voice']):
                accents.discard(ref['event_id'])
    return dict(wrong_bass=wrong_bass, velocity_errors=velocity_errors, short_attacks=short_attacks,
                tone_errors=tone_errors, rhythm_errors=rhythm_errors, unharmonized_leads=unharmonized_leads,
                pure=pure, melody=len(leads), melody_range=[min(n["pitch_midi"] for n in leads),
                                                          max(n["pitch_midi"] for n in leads)] if leads else [],
                accents=len(kept), reference_accents=len(accents), missing_accents=sorted(accents - kept),
                role_counts=dict(Counter(n["voice_role"] for n in rows)),
                decisions=dict(Counter(n["reason"] for n in arrangement.source_decisions)))


def audit_song(source, folder, index):
    initial = _inputs(source)
    built = arrange_piano_v2(source)
    raw = json.dumps(built.to_dict(), ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    path = folder / f"{index:02d}.json"
    path.write_bytes(raw)
    arr = PianoArrangement(**json.loads(path.read_bytes()))
    # 不采用文件自带的 valid、手掌路径或发声时长。
    result = validate_playability(arr.notes, source.clock, pedal=arr.pedal, profile="standard_easy",
                                  gate=source.gate, chords=source.chords,
                                  actual_measure_timeline=source.actual_measure_timeline)
    gates = gate_errors(source, result["sounding_spans"])
    mud = check_bass_mud(simulate_sounding_spans(arr.notes, arr.pedal, source.clock), source.chords)
    voice = _vocal_stats(source, arr.notes)
    music = _music(source, arr)
    final = _inputs(source)
    plan = arr.form_plan
    patterns = list(dict.fromkeys(s["main_pattern"] for s in plan["sections"]))
    seq = [s["main_pattern"] for s in plan["sections"]]
    switches = sum(a != b for a, b in zip(seq, seq[1:]))
    gauges = _metrics(arr.notes, source.clock)
    structure_ok = 1<=len(patterns)<=3 and switches<=3
    if uses_shared_plan(source.binding.get('accompaniment_policy_version')):
        parts = [[r['main_pattern'] for r in group] for _,group in groupby(plan['sections'],lambda s:s['part'])]
        switches = sum(x!=y for part in parts for x,y in zip(part,part[1:]))
        structure_ok = all(len(set(part))<=3 and sum(x!=y for x,y in zip(part,part[1:]))<=3 for part in parts)
        from piano_original_v38 import verify_record
        verify_record(source.accompaniment_v38,vars(arr))
    valid = (result["valid"] and not gates and not mud and initial == final and voice["longest"] < 4
             and structure_ok and switches == plan["macro_switches"]
             and bool(arr.notes) and not music["wrong_bass"] and not music["short_attacks"]
             and not music["velocity_errors"] and not music["missing_accents"]
             and not music["tone_errors"] and not music["rhythm_errors"])
    return dict(song=source.song, file=path.relative_to(ROOT).as_posix(), sha256=sha256(raw).hexdigest(),
                binding=source.binding, inputs=initial, unchanged={k: v == final[k] for k, v in initial.items()},
                origin_seconds=source.audio_origin_seconds, end_tick=source.score_end_tick,
                chord_count=len(source.chords), instrumental_sections=len(source.sections),
                short_windows=[c for c in source.chords if c["end_tick"] - c["start_tick"] < 120],
                first_on_tick=arr.notes[0]["on_tick"], last_up_tick=max(n["key_up_tick"] for n in arr.notes),
                min_written_ticks=min(n["written_end_tick"] - n["on_tick"] for n in arr.notes),
                meters=list(dict.fromkeys(b["meter"] for b in plan["bar_assignments"])), bpm=plan["bpm"],
                patterns=patterns, sequence=seq, switches=switches, measures=len(plan["bar_assignments"]),
                pedal=len(arr.pedal), fallbacks=len(arr.fallback_log),
                repairs=dict(Counter(n["action"] for n in arr.fallback_log)),
                repair_locations=[(n["measure"], n["problem"]["tick"], n["problem"]["code"], n["step"])
                                  for n in arr.fallback_log],
                physical_errors=result["errors"], gate_errors=gates, mud=mud, **gauges,
                voice=voice, music=music, valid=valid, physical_valid=result["valid"])


def table(rows):
    yield "| 歌曲 | 拍号 | BPM | 主织体 | 切换 | 左手 | 右手 | 踏板 | 降级 | 半音 | 毫米 | 次/秒 | 连续复读 | 硬错误 | 门控 | 浑浊 | 人声/吉他 |"
    yield "|" + "---|" * 17
    for r in rows:
        unchanged = r["unchanged"]
        yield "| " + " | ".join(map(str, (r["song"].split(" - ")[-1], "、".join(r["meters"]), r["bpm"],
             "、".join(r["patterns"]), r["switches"], r["hands"]["left"]["notes"], r["hands"]["right"]["notes"],
             r["pedal"], r["fallbacks"], r["max_semitones"], f'{r["max_mm"]:.2f}', r["peak_1s"],
             r["voice"]["longest"], len(r["physical_errors"]), len(r["gate_errors"]), len(r["mud"]),
             "一致" if unchanged["voice"] and unchanged["guitar"] else "变化"))) + " |"


def main():
    folder = ROOT / "output/piano_stage2"
    folder.mkdir(parents=True, exist_ok=True)
    rows = []
    for i, source in enumerate(iter_song_sources(), 1):
        row = audit_song(source, folder, i)
        rows.append(row)
        print(i, row["song"], row["valid"], row["repairs"], flush=True)
    report = dict(profile="standard_easy", beam_width=128, songs=rows,
                  passed=sum(r["valid"] for r in rows), total=len(rows))
    (ROOT / "maintained/Piano_Stage2_全库审计.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False) + "\n", encoding="utf-8")
    print("\n".join(table(rows)))
    if report["total"] != 23 or report["passed"] != 23:
        raise SystemExit("全库验收未通过，见逐曲诊断")


if __name__ == "__main__":
    main()
