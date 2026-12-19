"""钢琴第二阶段可在无私人曲库的环境里运行的合成回归。"""
from collections import Counter
from copy import deepcopy
import json
from math import dist
import unittest

from audit_piano_v2 import gate_errors
from piano_v2_arrange import (PianoArrangement, REPAIRS, _note, _repair, arrange_piano_v2,
                              solve_candidates)
from piano_v2_fingering import contact
from piano_v2_form import plan_form, velocities
from piano_v2_patterns import GRID, adapt_pattern, for_meter, load_patterns, realize_bar
from piano_v2_source import PianoClock, PianoSongSource
from piano_v2_validate import validate_playability
from piano_v2_voicing import (bass_line, inversions, motion, pitch_classes, right_pitches,
                              vocal_overlap, voice_leading)


def fixture(n=1, meter=(4, 4), bpm=90, progression=None):
    length = 1920 * meter[0] // meter[1]
    total = n * length
    v = dict(events=[], timing=dict(steady_tempo_bpm=bpm, score_start_quarter=0, knots=[
        dict(quarter=0, seconds=0.), dict(quarter=total / 480, seconds=total / 8 / bpm)]),
        statistics=dict(total_ticks=total, bar_ticks=length))
    bars, measures = [], []
    for i in range(n):
        a, z = i * length, (i + 1) * length
        bars.append(dict(number=i + 1, start_tick=a, end_tick=z, meter=list(meter), pickup=False))
        events = []
        for j, (offset, stop, pc, quality, bass) in enumerate(progression or [(0, length, 0, "", 0)]):
            events.append(dict(chord_id=f"{i}_{j}", start_tick=a + offset, end_tick=a + stop, measure=i + 1,
                               root_pc=pc, quality=quality, bass_pc=bass, sounding_name=f"{pc}{quality}"))
        measures.append(dict(events=events))
    clock = PianoClock(v)
    clock.actual_measure_timeline = bars
    gate = {k + "_intervals": [] for k in ("rest", "ringout", "allowed_onset", "texture_onset", "lead_opened")}
    ir = dict(lead_voice=[], sections=[])
    report = dict(pre_classification_leads=[], pure_strum_sections=[], strum_groups=[],
                  replay=dict(evidence=dict(gate=gate, melody=dict(polyphonic_ir=ir, notes=[]))))
    return PianoSongSource("synthetic", {}, v, bars, dict(measures=measures), report, clock, [], {}, {})


def span(source, a, z, sid="inst"):
    return dict(section_id=sid, start_tick=a, end_tick=z,
                start_seconds=source.clock.seconds(a), end_seconds=source.clock.seconds(z))


def intro(source):
    s = dict(span(source, 0, source.score_end_tick), kind="intro")
    source.sections.append(s)
    source.gate["allowed_onset_intervals"].append(s)
    source.gate["texture_onset_intervals"].append(s)
    return s


def sing(source, tick, pitch, length=120):
    source.accepted_vocal_project["events"].append(
        dict(role="main", pitch_midi=pitch, start_tick=tick, duration_ticks=length, lyric="字"))


def replay(source, arrangement):
    return validate_playability(arrangement.notes, source.clock, pedal=arrangement.pedal, profile="standard_easy",
                                chords=source.chords, gate=source.gate, actual_measure_timeline=source.actual_measure_timeline)


class PatternTests(unittest.TestCase):
    def test_all_meters_and_tokens(self):
        pats = load_patterns()
        self.assertEqual(len(pats), 16)
        self.assertEqual(Counter(m for p in pats.values() for m in p.meters),
                         {"4/4": 7, "3/4": 4, "6/8": 2, "2/4": 2, "4/8": 2})
        for p in pats.values():
            for meter in p.meters:
                bpm = 150 if p.above_bpm else 70
                s = fixture(meter=tuple(map(int, meter.split("/"))), bpm=bpm)
                rows = realize_bar(s.actual_measure_timeline[0], s.chords, p, bpm=bpm)
                self.assertEqual({r["hand"] for r in rows}, {"left", "right"})
                self.assertTrue(all(0 <= r["on_tick"] <= r["written_end_tick"] - GRID
                                    < s.score_end_tick for r in rows))
                for r in rows:
                    if meter == "6/8" and r["strong"]:
                        self.assertIn(r["on_tick"], (0, 720))
                self.assertTrue(replay(s, arrange_piano_v2(s))["valid"])

    def test_speed_and_grouping(self):
        self.assertIn("P4_SLOW_FLOW_16", {p.id for p in for_meter("4/4", 74)})
        self.assertNotIn("P4_SLOW_FLOW_16", {p.id for p in for_meter("4/4", 74.01)})
        self.assertNotIn("P3_WALTZ_FAST", {p.id for p in for_meter("3/4", 125)})
        self.assertEqual({p.id for p in for_meter("3/4", 188)}, {"P3_WALTZ_FAST", "P3_WALTZ_CHORUS"})
        for p in for_meter("3/4", 188):
            self.assertTrue(all(t % 4 == 0 for t, _ in p.right))
        self.assertEqual(adapt_pattern(load_patterns()["P4_CHORUS_DRIVE"], "4/8", 95).groups, (4, 4))

    def test_short_and_off_grid_chords(self):
        for length in (15, 59):
            s = fixture(2)
            c = s.chords[0]
            c["start_tick"] = 1920 - length
            a = arrange_piano_v2(s)
            self.assertEqual(min(n["on_tick"] for n in a.notes), 1920)
        s = fixture(progression=[(0, 465, 0, "", 0), (465, 480, 4, "", 4), (480, 1920, 9, "m", 9)])
        a = arrange_piano_v2(s)
        self.assertFalse(any(465 <= n["on_tick"] < 480 or n["chord_id"] == "0_1" for n in a.notes))
        self.assertTrue(all(n["written_end_tick"] <= 465 for n in a.notes if n["on_tick"] < 465))

    def test_pickup_and_long_bar(self):
        s = fixture()
        b, c = s.actual_measure_timeline[0], s.chords[0]
        b.update(pickup=True, end_tick=480)
        c["end_tick"] = 480
        events = realize_bar(b, [c], "P4_STEADY_COMP")
        self.assertEqual([(r["unit"], r["token"]) for r in events], [(12, "B"), (12, "T")])
        b.update(pickup=False, end_tick=10080)
        c["end_tick"] = 10080
        events = realize_bar(b, [c], "P4_STEADY_COMP")
        self.assertEqual(events[-1]["written_end_tick"], 10080)
        self.assertTrue(any(e["on_tick"] == 9600 for e in events))

    def test_three_changes_do_not_restart_the_pattern(self):
        s = fixture(progression=[(0, 480, 0, "", 0), (480, 960, 7, "", 11), (960, 1920, 9, "m", 9)])
        moves = realize_bar(s.actual_measure_timeline[0], s.chords, "P4_STEADY_COMP")
        self.assertEqual([m["token"] for m in moves if m["hand"] == "right"], ["D", "T", "D", "T"])
        self.assertEqual(list(bass_line(s.chords).values()), [48, 47, 45])
        a = arrange_piano_v2(s)
        self.assertEqual([n["pitch_midi"] for n in a.notes if n["voice_role"] == "bass"], [48, 47, 45])
        self.assertTrue(replay(s, a)["valid"])

    def test_four_changes_follow_actual_windows(self):
        s = fixture(progression=[(480*i, 480*(i+1), p, "", p) for i, p in enumerate((0, 5, 7, 0))])
        a = arrange_piano_v2(s)
        self.assertEqual(set(n["chord_id"] for n in a.notes), {c["chord_id"] for c in s.chords})
        for n in a.notes:
            c = next(c for c in s.chords if c["chord_id"] == n["chord_id"])
            self.assertLessEqual(c["start_tick"], n["on_tick"])
            self.assertLessEqual(n["written_end_tick"], c["end_tick"])


class FormAndVoicingTests(unittest.TestCase):
    def test_colors_and_geometry(self):
        for quality, desired in [("", {4}), ("m", {3}), ("sus2", {2}), ("sus4", {5}), ("add9", {4, 2}),
                                 ("7", {4, 10}), ("maj7", {4, 11}), ("m7b5", {3, 6, 10})]:
            for root in range(12):
                c = dict(root_pc=root, quality=quality, bass_pc=root, capo=6, shape_name="ignored")
                shapes = inversions(c)
                self.assertTrue(shapes)
                for shape in shapes:
                    self.assertLessEqual(shape[-1] - shape[0], 10)
                    self.assertTrue(desired <= {(p - root) % 12 for p in shape})
                    self.assertTrue(all(55 <= p <= 76 and p % 12 in pitch_classes(c) for p in shape))
                    self.assertLessEqual(dist(contact({"pitch_midi": shape[0]}),
                                              contact({"pitch_midi": shape[-1]})), 145)

    def test_common_tones(self):
        s = fixture(progression=[(0, 960, 0, "", 0), (960, 1920, 9, "m", 9)])
        x, y = voice_leading(s.chords, plan_form(s)["bar_assignments"], []).values()
        self.assertEqual(len(set(x) & set(y)), 2)
        self.assertLess(motion(x, y), 2)
        self.assertNotEqual(right_pitches("T", s.chords[0], x, [x[-1]])[-1], x[-1])

    def test_form_limits_across_instrumental_and_dynamic_curve(self):
        s = fixture(41)
        s.sections.append(dict(span(s, 3840, 5760), kind="interlude"))
        windows = s.shared_analysis["harmony_windows"] = []
        for i, b in enumerate(s.actual_measure_timeline):
            high = i // 5 % 2
            level = .24 if high else .03
            windows.append(dict(b, accompaniment_rms=level, harmonic_rms=level, drum_rms=.13 * high,
                                drum_ratio=.6 * high))
            sing(s, b["start_tick"], 72 if high else 62)
        p = plan_form(s)
        self.assertEqual(p, plan_form(s))
        self.assertLessEqual(len(p["main_patterns"]), 3)
        self.assertIn(p["macro_switches"], (1, 2, 3))
        self.assertEqual(p["sections"][0]["measures"], [1, 2, 4, 5])
        self.assertTrue(any(g["form"].endswith("chorus") for g in p["sections"]))
        self.assertTrue(all(g["full_bars"] >= 4 for g in p["sections"][:-1]))
        for b in p["bar_assignments"]:
            levels = velocities(b, 3, strong=True)
            self.assertIn(levels[-1] - levels[0], range(8, 19))
            self.assertTrue(48 <= velocities(b, 1, bass=True)[0] <= 80)
            self.assertTrue(68 <= velocities(b, 1, melody=True)[0] <= 92)
            self.assertTrue(82 <= velocities(b, 1, melody=True, accent=True)[0] <= 100)

    def test_singing_density_and_repeated_top(self):
        s = fixture(4)
        duplicate = []
        for t in range(0, s.score_end_tick, 240):
            sing(s, t, 72, 240)
            duplicate.append(dict(on_tick=t, hand="right", pitch_midi=72))
        a = arrange_piano_v2(s)
        self.assertTrue(all(b["thin"] for b in a.form_plan["bar_assignments"]))
        self.assertEqual(a.validation_report["vocal_overlap"]["longest"], 0)
        bad = vocal_overlap(duplicate, s.accepted_vocal_project["events"], s.actual_measure_timeline)
        self.assertEqual((bad["longest"], bad["windows"][0]["ratio"]), (32, 1.))
        wide, thin = (realize_bar(s.actual_measure_timeline[0], [s.chords[0]], "P4_BROKEN_8", thin=x)
                      for x in (False, True))
        self.assertLess(len(thin), len(wide))
        self.assertNotIn(64, right_pitches("T", s.chords[0], (60, 64, 67), [65]))


class InstrumentalTests(unittest.TestCase):
    def test_strum_exact_attacks_and_slash_bass(self):
        s = fixture(progression=[(0, 480, 8, "", 8), (480, 960, 1, "", 5), (960, 1920, 3, "", 3)])
        section = intro(s)
        s.pure_strum_sections.append(dict(section, strum_count=4))
        for i, t in enumerate((0, 240, 480, 960)):
            s.instrumental_arrangement_v2["strum_groups"].append(
                dict(id=str(i), direction="up" if t == 240 else "down", start_tick=t, action_span_ticks=240))
        a = arrange_piano_v2(s)
        self.assertEqual(sorted({n["on_tick"] for n in a.notes}), [0, 240, 480, 960])
        self.assertEqual([n["pitch_midi"] % 12 for n in a.notes if n["hand"] == "left"], [8, 5, 3])
        self.assertNotIn("melody", {n["voice_role"] for n in a.notes})
        down, up = ([n["velocity"] for n in a.notes if n["on_tick"] == t and n["hand"] == "right"]
                    for t in [0, 240])
        self.assertGreater(len(down), len(up))
        self.assertGreater(max(down), max(up))
        self.assertFalse(gate_errors(s, replay(s, a)["sounding_spans"]))

    def test_melody_and_verified_reopening(self):
        s = fixture()
        intro(s)
        g = s.gate
        g["allowed_onset_intervals"] = [span(s, 0, 480), span(s, 720, 960), span(s, 1440, 1920)]
        g["texture_onset_intervals"] = [span(s, 0, 480), span(s, 1440, 1920)]
        g["lead_opened_intervals"] = [span(s, 720, 960)]
        g["ringout_intervals"] = [span(s, 480, 720)]
        g["rest_intervals"] = [span(s, 960, 1440)]
        for i, (t, pitch) in enumerate(((0, 54), (480, 61), (720, 57), (840, 59), (1200, 60), (1440, 59))):
            s.polyphonic_ir["lead_voice"].append(dict(span(s, t, min(1920, t + 720)), event_id=str(i),
                pitch_midi=pitch, verified_attack=t != 840, melody_accent=t == 720))
        a = arrange_piano_v2(s)
        melody = [n for n in a.notes if n["voice_role"] == "melody"]
        self.assertEqual([n["on_tick"] for n in melody], [0, 720, 1440])
        self.assertEqual([n["pitch_midi"] % 12 for n in melody], [6, 9, 11])
        self.assertTrue(all(60 <= n["pitch_midi"] <= 84 for n in melody))
        self.assertTrue(melody[1]["melody_accent"])
        self.assertEqual(melody[0]["written_end_tick"], 720)
        self.assertEqual(melody[1]["written_end_tick"], 960)
        self.assertEqual(len([n for n in a.notes if 720 <= n["on_tick"] < 960]), 1)
        result = replay(s, a)
        self.assertTrue(result["valid"])
        self.assertFalse(gate_errors(s, result["sounding_spans"]))
        corrupted = [dict(melody[1], voice_role="inner", sound_end_tick=960)]
        self.assertTrue(gate_errors(s, corrupted))

    def test_accent_priority_and_dense_repetitions(self):
        s = fixture(bpm=120)
        intro(s)
        for i in range(16):
            s.polyphonic_ir["lead_voice"].append(dict(span(s, 120*i, 120*(i+1)), pitch_midi=67,
                event_id=str(i), verified_attack=True, melody_accent=i % 4 == 0))
        a = arrange_piano_v2(s)
        melody = [n for n in a.notes if n["voice_role"] == "melody"]
        self.assertEqual([n["on_tick"] for n in melody if n["melody_accent"]], [0, 480, 960, 1440])
        self.assertLessEqual(len(melody), 10)
        self.assertTrue(any(r["reason"] == "dense_ornament" for r in a.source_decisions))

    def test_wait_until_a_full_slot_before_a_rest(self):
        s = fixture()
        intro(s)
        s.gate["rest_intervals"] = [span(s, 88, 360)]
        s.gate["texture_onset_intervals"] = [span(s, 0, 88), span(s, 360, 1920)]
        a = arrange_piano_v2(s)
        self.assertEqual(a.notes[0]["on_tick"], 360)
        self.assertTrue(all(n["written_end_tick"] - n["on_tick"] >= 120 for n in a.notes))
        self.assertTrue(replay(s, a)["valid"])

    def test_pedal_refresh_and_json_round_trip(self):
        s = fixture(4, bpm=60)
        original = deepcopy(s.accepted_vocal_project)
        a = arrange_piano_v2(s)
        b = PianoArrangement(**json.loads(json.dumps(a.to_dict(), allow_nan=False)))
        self.assertTrue(replay(s, b)["valid"])
        self.assertEqual(s.accepted_vocal_project, original)
        self.assertEqual(a.to_dict(), arrange_piano_v2(s).to_dict())
        self.assertGreaterEqual(len(a.pedal), 8)
        self.assertTrue(all(n["key_up_tick"] <= n["written_end_tick"] for n in a.notes))
        self.assertTrue(all(1 <= n["finger"] <= 5 and n["palm_x_mm"] > 0 for n in b.notes))


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.s = fixture(2, bpm=120)
        self.plan = plan_form(self.s)
        self.chord = self.s.chords[0]
        self.chords = {c["chord_id"]: c for c in self.s.chords}

    def candidate(self, p, t=0, up=480, role="accompaniment", hand="right", strong=True):
        n = _note(self.chord, self.plan["bar_assignments"][0], "vocal_001", hand, role, p, t, up, 62,
                  strong=strong)
        n["id"] = f"{p}_{t}_{role}"
        return n

    def test_wide_chord_repaired_with_inversion(self):
        a = solve_candidates(self.s, [self.candidate(p) for p in (55, 64, 72)], self.plan)
        self.assertEqual(a.fallback_log[0]["step"], 1)
        self.assertEqual({n["pitch_midi"] % 12 for n in a.notes}, {0, 4, 7})
        self.assertTrue(replay(self.s, a)["valid"])

    def test_narrow_move_keeps_the_bass_and_score_duration(self):
        rows = [self.candidate(36, up=479, hand="left", role="bass"),
                self.candidate(48, t=480, up=960, hand="left", role="bass")]
        a = solve_candidates(self.s, rows, self.plan)
        self.assertEqual(a.fallback_log[0]["step"], 5)
        self.assertEqual(a.notes[0]["written_end_tick"], 479)
        self.assertLess(a.notes[0]["key_up_tick"], 479)
        self.assertTrue(a.pedal)
        self.assertTrue(replay(self.s, a)["valid"])

    def test_eight_distinct_operations(self):
        self.assertEqual(len(REPAIRS), 8)
        config = dict(tick=0, hand="right")
        for step, pitches in ((1, [55, 64, 72]), (2, [55, 72]), (3, [60, 64, 72]),
                              (4, [60, 64, 67]), (7, [55, 64, 72]), (8, [60, 64, 67])):
            rows = [self.candidate(p) for p in pitches]
            before = deepcopy(rows)
            _repair(step, rows, config, self.s, self.chords)
            self.assertNotEqual(before, rows, step)
            if step == 2:
                self.assertEqual(abs(rows[0]["pitch_midi"] - before[0]["pitch_midi"]), 12)
            if step == 3:
                self.assertIn("left", {r["hand"] for r in rows})
            if step == 7:
                self.assertEqual(rows[-1]["on_tick"], 120)
        rows = [self.candidate(64, strong=False), self.candidate(60, role="melody")]
        _repair(6, rows, config, self.s, self.chords)
        self.assertEqual([n["voice_role"] for n in rows], ["melody"])

    def test_second_attack_rebound(self):
        rows = [self.candidate(60, up=480, role="melody"),
                self.candidate(60, t=480, up=960, role="melody")]
        a = solve_candidates(self.s, rows, self.plan)
        self.assertEqual(a.fallback_log[0]["problem"]["code"], "REBOUND")
        self.assertEqual([n["on_tick"] for n in a.notes], [0, 480])
        self.assertTrue(replay(self.s, a)["valid"])

    def test_crossed_hands_keep_the_formal_bass(self):
        rows = [self.candidate(48, hand="left", role="bass"), self.candidate(43)]
        a = solve_candidates(self.s, rows, self.plan)
        self.assertEqual(a.fallback_log[0]["problem"]["code"], "CROSSING")
        self.assertEqual([n["pitch_midi"] for n in a.notes], [48, 55])
        self.assertTrue(replay(self.s, a)["valid"])

    def test_low_second_is_detected_only_after_replay(self):
        rows = [self.candidate(36, hand="left", role="bass"),
                self.candidate(40, hand="left", role="bass_motion")]
        a = solve_candidates(self.s, rows, self.plan)
        self.assertEqual(a.fallback_log[0]["problem"]["code"], "LOW_INTERVAL")
        self.assertTrue(replay(self.s, a)["valid"])
        self.assertEqual({n["pitch_midi"] % 12 for n in a.notes}, {0, 4})

    def test_independent_fingering_rejects_corrupted_json(self):
        a = arrange_piano_v2(self.s)
        self.assertTrue(a.validation_report["valid"])
        a.notes[0]["palm_x_mm"] += 12
        self.assertFalse(replay(self.s, a)["valid"])


if __name__ == "__main__":
    unittest.main()
