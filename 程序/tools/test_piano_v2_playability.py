"""Permanent Stage 1 regressions. Real-song cases need the local release."""
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
import json
from random import Random
import unittest
from unittest.mock import patch

import mido

from accompaniment_analysis import SongClock
from piano_v2_fingering import (BLACK_BASE_MM, BLACK_TOP_MM, KEYBOARD, PAIR_LIMITS, PROFILES,
                                FingeringError, key_geometry, minimum_move_ms, solve_fingering)
from piano_v2_pedal import check_bass_mud, plan_pedal, simulate_sounding_spans
from piano_v2_source import AUDIT, RECEIVED, ROOT, _clip, _harmony, check_midi, iter_song_sources
from piano_v2_validate import validate_playability


def timing(total=7680, knots=((0, 0), (16, 7.68))):
    # One millisecond per tick unless an explicit tempo curve is given.
    return SongClock(dict(timing=dict(score_start_quarter=0,
                                     knots=[dict(quarter=q, seconds=s) for q, s in knots]),
                          statistics=dict(total_ticks=total, bar_ticks=1920)))


def note(p, start=0, up=240, finger=3, hand="left", **kw):
    return dict(dict(pitch_midi=p, on_tick=start, key_up_tick=up, written_end_tick=up,
                     finger=finger, hand=hand), **kw)


def chord(start=0, end=1920, root=0, **kw):
    return dict(start_tick=start, end_tick=end, root_pc=root, quality="", bass_pc=root, **kw)


def pedal(*ticks):
    return [dict(tick=t, control=64, value=127 if i % 2 == 0 else 0) for i, t in enumerate(ticks)]


def classic_cases():
    return [
        ("FINGER_BUSY", "right", 0, [note(60, hand="right"), note(64, hand="right")]),
        ("SAME_KEY", "both", 0, [note(60), note(60, hand="right")]),
        ("CROSSING", "both", 0, [note(65), note(60, hand="right")]),
        ("MOVE_TIME", "left", 480, [note(36, 0, 479, 5), note(60, 480, 960, 1)]),
    ]


class PhysicalTests(unittest.TestCase):
    def setUp(self):
        self.clock = timing()

    def codes(self, ns, **kw):
        return {e["code"] for e in validate_playability(ns, self.clock, **kw)["errors"]}

    def test_mode_0a_four_counterexamples(self):
        for code, hand, tick, rows in classic_cases():
            with self.subTest(code=code):
                errors = validate_playability(rows, self.clock)["errors"]
                self.assertEqual(len(errors), 1)
                e, = errors
                self.assertEqual((e["measure"], e["tick"], e["hand"], e["code"]), (1, tick, hand, code))
                self.assertAlmostEqual(e["seconds"], tick / 1000)
                self.assertTrue(e["detail"] and e["suggestion"])
                if code == "MOVE_TIME":
                    self.assertIn("1.000 ms", e["detail"])
                    self.assertIn("320 ms", e["detail"])
                if code != "FINGER_BUSY":
                    with self.assertRaises(FingeringError) as failure:
                        solve_fingering(rows, self.clock)
                    self.assertEqual(failure.exception.tick, tick)

    def test_left_palm_matches_serialized_python311_value(self):
        # The on-disk coordinate depends on pitch-ordered, left-to-right addition.
        expected = 490.9805555566666
        chord = [note(p, finger=f, fixed_finger=f) for p, f in ((51, 5), (58, 2), (60, 1))]
        for rows in (chord, chord[::-1]):
            with self.subTest(order=[n["pitch_midi"] for n in rows]):
                played = solve_fingering(rows, self.clock)
                self.assertEqual([n["palm_x_mm"] for n in played], [expected] * 3)
                # Give the independent validator no suggested palm position.
                audit = validate_playability(rows, self.clock)
                self.assertTrue(audit["valid"], audit["errors"])
                position, = audit["hand_positions"]
                self.assertEqual(position["palm_x_mm"], expected)

    def test_keyboard_geometry_and_range(self):
        self.assertEqual(set(KEYBOARD), set(range(21, 109)))
        white = [k for k in KEYBOARD.values() if not k.is_black]
        self.assertEqual([k.white_index for k in white], list(range(52)))
        self.assertEqual((BLACK_BASE_MM, BLACK_TOP_MM), (11.5, 10.0))
        for i in range(21, 97):
            self.assertAlmostEqual(KEYBOARD[i+12].x_mm - KEYBOARD[i].x_mm, 165.2)
        self.assertAlmostEqual(KEYBOARD[67].x_mm - KEYBOARD[60].x_mm, 94.4)
        self.assertEqual(KEYBOARD[60][1:5], (0., 50., 0., False))
        self.assertEqual(KEYBOARD[61][1:5], (50., 145., 13., True))
        self.assertNotAlmostEqual(KEYBOARD[70].x_mm - KEYBOARD[60].x_mm,
                                  KEYBOARD[72].x_mm - KEYBOARD[62].x_mm)
        for p in (20, 109, 21.5):
            with self.assertRaises(ValueError):
                key_geometry(p)
            self.assertIn("KEY_RANGE", self.codes([note(p)]))
        for p in (21, 108):
            self.assertFalse(self.codes([note(p)]))

    def test_physical_and_semitone_limits(self):
        for upper in (72, 76):
            ns = [note(60, finger=5), note(upper, finger=1)]
            self.assertIn("HAND_SPAN", self.codes(ns))
            with self.assertRaises(FingeringError):
                solve_fingering(ns, self.clock)
        self.assertFalse(self.codes([note(60, finger=5), note(72, finger=1)], profile="advanced"))
        self.assertIn("HAND_SPAN", self.codes([note(61, finger=5, y_mm=145.), note(70, finger=1, y_mm=50.)],
                                 profile="small_hand"))
        self.assertIn("HAND_SPAN", self.codes([note(60, finger=5), note(70, finger=1, y_mm=140.)]))
        self.assertFalse(self.codes([note(60, finger=5), note(70, finger=1)]))

    def test_all_ten_pairs_in_both_hands(self):
        limits = [(7,5), (9,7), (10,8), (10,9), (3,2), (5,4), (7,6), (3,2), (5,4), (3,2)]
        self.assertEqual([PAIR_LIMITS[k] for k in sorted(PAIR_LIMITS)], limits)
        for (a, b), (hard, _) in PAIR_LIMITS.items():
            for hand, f, g in (("left", b, a), ("right", a, b)):
                for delta in (hard, hard+1):
                    ns = [note(60, finger=f, hand=hand, fixed_finger=f),
                          note(60+delta, finger=g, hand=hand, fixed_finger=g)]
                    self.assertEqual("FINGER_SPAN" in self.codes(ns), delta > hard)
                    if delta > hard:
                        with self.assertRaises(FingeringError):
                            solve_fingering(ns, self.clock)
        self.assertIn("FINGER_SPAN", self.codes([note(60, finger=5), note(64, finger=4), note(69, finger=1)]))

    def test_count_and_finger_order(self):
        for name, capacities in (("standard_easy", (3,4)), ("small_hand", (3,3)), ("advanced", (5,5))):
            for hand, limit in zip(("left","right"), capacities):
                notes = [note(60+i, hand=hand) for i in range(limit + 1)]
                self.assertIn("KEY_COUNT", self.codes(notes, profile=name))
                with self.assertRaises(FingeringError):
                    solve_fingering(notes, self.clock, name)
                solved = solve_fingering(notes[:-1], self.clock, name)
                self.assertFalse(self.codes(solved, profile=name))
        self.assertIn("FINGER_ORDER", self.codes([note(60, finger=1), note(63, finger=5)]))
        self.assertEqual(PROFILES["standard_easy"].max_mm, 145)

    def test_hand_interference_depth_and_crossing(self):
        self.assertIn("INTERFERENCE", self.codes([note(60), note(62, hand="right")]))
        self.assertFalse(self.codes([note(60), note(61, hand="right")]))
        touch = [note(60, y_mm=49), note(61, hand="right", y_mm=51)]
        self.assertIn("INTERFERENCE", self.codes(touch))
        with self.assertRaises(FingeringError):
            solve_fingering(touch, self.clock)
        self.assertFalse(self.codes([note(65), note(60, hand="right")], allow_crossing=True))
        self.assertIn("SAME_KEY", self.codes([note(65), note(65, hand="right")], allow_crossing=True))

    def test_rebound_even_when_switching_hands(self):
        for delay in (0, 39, 40):
            ns = [note(60, 0, 240), note(60, 240+delay, 480, hand="right")]
            self.assertEqual("REBOUND" in self.codes(ns), delay < 40)
            if delay < 40:
                with self.assertRaises(FingeringError):
                    solve_fingering(ns, self.clock)
            else:
                self.assertFalse(self.codes(solve_fingering(ns, self.clock)))

    def test_move_bands_chord_setup_and_last_release(self):
        for d, minimum in ((0,0), (20,90), (50,90), (51,140), (101,220), (166,320),
                           (251,450), (330,450), (331,float("inf"))):
            self.assertEqual(minimum_move_ms(d), minimum)
            self.assertEqual(minimum_move_ms(d, 3), minimum + 50)
        self.assertIn("MOVE_DISTANCE", self.codes([note(30), note(88, 2500, 3000)]))
        chord_notes = [note(p, 500, 900, f) for p, f in ((60,5),(64,3),(67,1))]
        for gap in (49,50):
            ns = [note(64, 0, 500-gap)] + chord_notes
            self.assertEqual("MOVE_TIME" in self.codes(ns), gap < 50)
        ns = [note(48, 0, 100, 5), note(55, 0, 479, 1), note(70, 480, 800, 1)]
        self.assertIn("MOVE_TIME", self.codes(ns))
        with self.assertRaises(FingeringError):
            solve_fingering(ns, self.clock)

    def test_absolute_seconds_across_tempo_and_measure_change(self):
        clock = timing(knots=((0,-1.), (1,-.52), (2,-.28)))
        ns = [note(60, 0, 460), note(60, 500, 900)]
        result = validate_playability(ns, clock, actual_measure_timeline=[dict(start_tick=0), dict(start_tick=480)])
        e, = result["errors"]
        self.assertEqual((e["measure"], e["tick"], e["code"]), (2, 500, "REBOUND"))
        self.assertAlmostEqual(e["seconds"], -.51)
        self.assertIn("30.000", e["detail"])

    def test_dynamic_programming_reserves_a_finger_across_barlines(self):
        ns = [note(60, 1800, 2400, hand="right"), note(64, 1920, 2210, hand="right", fixed_finger=2),
              note(67, 2040, 2160, hand="right", fixed_finger=5), note(48, 1700, 2300),
              note(69, 3900, 4300, hand="right")]
        prior = deepcopy(ns)
        for width in (64, 128, 256):
            played = solve_fingering(ns, self.clock, beam_width=width)
            self.assertEqual([n["finger"] for n in played[:3]], [1,2,5])
            self.assertEqual(len({n["palm_x_mm"] for n in played[:3]}), 1)
            self.assertFalse(self.codes(played))
        self.assertEqual(prior, ns)
        with self.assertRaises(FingeringError) as failure:
            solve_fingering([dict(ns[0], fixed_finger=3), *ns[1:]], self.clock)
        self.assertEqual((failure.exception.tick, failure.exception.hand), (1920, "right"))

    def test_tampered_fingering_and_position(self):
        self.assertIn("FINGER_CHANGE", self.codes([note(64, finger_changes=[dict(tick=120, finger=5)])]))
        self.assertIn("FINGER_CHANGE", self.codes([note(60, id="n"), note(60, 50, 160, 2, id="n")]))
        self.assertIn("PALM_MISMATCH", self.codes([note(65, palm_x_mm=0, valid=True)]))
        self.assertIn("FINGER", self.codes([note(60, finger=6)]))
        self.assertIn("FIXED_FINGER", self.codes([note(60, fixed_finger=1)]))
        with self.assertRaises(FingeringError):
            solve_fingering([note(64, finger_changes=[dict(tick=120, finger=5)])], self.clock)
        self.assertIn("CONTACT", self.codes([note(61, y_mm=5)]))
        for n in (note(60, -1), note(60, 0, 0), note(60, 0, 7690), note(60, written_end_tick=7690)):
            self.assertIn("TIME_RANGE", self.codes([n]))

class PedalTests(unittest.TestCase):
    def setUp(self):
        self.clock = timing(total=1920)
        self.chords = [chord(0, 960), chord(960, 1920, 7)]
        self.notes = solve_fingering([note(36, 0, 360), note(43, 960, 1300)], self.clock)

    def test_legato_change_and_independent_simulation(self):
        steps = plan_pedal(self.notes, self.chords, self.clock)
        self.assertEqual(steps, pedal(60, 990, 1020, 1920))
        spans = simulate_sounding_spans(self.notes, steps, self.clock)
        self.assertEqual([n["sound_end_tick"] for n in spans], [990, 1920])
        self.assertFalse(check_bass_mud(spans, self.chords))
        # No self-certification from the solver, simulation, or planner.
        with patch("piano_v2_pedal.simulate_sounding_spans", side_effect=AssertionError), \
             patch("piano_v2_pedal.check_bass_mud", side_effect=AssertionError), \
             patch("piano_v2_fingering.solve_fingering", side_effect=AssertionError):
            result = validate_playability(self.notes, self.clock, pedal=steps, chords=self.chords)
        self.assertEqual(result["sounding_spans"], spans)
        self.assertTrue(result["valid"], result["errors"])

    def test_across_tempo_change_and_short_attack(self):
        clock = timing(1920, ((0,-2), (2,-1.04), (2.04,-1.02), (4,-.5)))
        steps = plan_pedal(self.notes, self.chords, clock)
        self.assertEqual(len(steps), 4)
        self.assertNotEqual(steps[1]["tick"], 990)
        result = validate_playability(solve_fingering(self.notes, clock), clock,
                                      pedal=steps, chords=self.chords)
        self.assertTrue(result["valid"], result["errors"])
        ns = [self.notes[0], note(43, 960, 997)]
        self.assertEqual(plan_pedal(ns, self.chords, self.clock), pedal(60, 960))
        self.assertIn("PEDAL_MISS", self._codes(ns, pedal(60, 990, 1020, 1900), chords=self.chords))
        self.assertIn("PEDAL_RETAKE", self._codes(ns, pedal(60, 990, 1000, 1900), chords=self.chords))

    def _codes(self, ns, steps, **kw):
        return {e["code"] for e in validate_playability(ns, self.clock, pedal=steps, **kw)["errors"]}

    def test_independent_written_key_and_sound_ends(self):
        ns = solve_fingering([note(36, 0, 200, written_end_tick=600, role="bass"), note(43, 400, 600, role="bass"),
                               note(48, 800, 1200)], self.clock)
        steps = plan_pedal(ns, [chord()], self.clock)
        result = validate_playability(ns, self.clock, pedal=steps, chords=[chord()])
        self.assertTrue(result["valid"], result["errors"])
        n = result["sounding_spans"][0]
        self.assertEqual((n["on_tick"], n["key_up_tick"], n["written_end_tick"], n["sound_end_tick"]),
                         (0, 200, 600, 1920))
        self.assertAlmostEqual(n["sound_end_sec"], 1.92)
        self.assertFalse(check_bass_mud(result["sounding_spans"], [chord()]))

    def test_very_low_bass_caught_before_pedal_down_needs_an_immediate_clear(self):
        ns = solve_fingering([note(33, 0, 250), note(43, 960, 1200)], self.clock)
        steps = plan_pedal(ns, self.chords, self.clock)
        self.assertEqual(steps, pedal(60, 960, 1020, 1920))
        self.assertFalse(self._codes(ns, steps, chords=self.chords))
        self.assertIn("SUB_BASS", self._codes(ns, pedal(60, 990, 1020, 1920), chords=self.chords))

    def test_tiny_retake_window_uses_first_representable_tick(self):
        clock = timing(1920, ((0, 0.), (1, .72)))
        ns = [note(36, 0, 29)]
        steps = plan_pedal(ns, [chord()], clock)
        self.assertEqual(steps, pedal(28, 1920))
        self.assertFalse(plan_pedal([dict(ns[0], key_up_tick=28)], [chord()], clock))

    def test_real_low_triad_and_continuous_threshold(self):
        for pitches, code in [([36,40,43], "LOW_CLUSTER"), ([36,39], "LOW_INTERVAL"),
                              ([36,38], "LOW_INTERVAL"), ([33,40], "SUB_BASS")]:
            ns = [note(p, 0, 101 if p >= 36 else 1, 5-i) for i,p in enumerate(pitches)]
            ns.extend([note(72, t, t+5, hand="right") for t in range(20,100,20)])
            self.assertIn(code, self._codes(ns, []))
            simulated = simulate_sounding_spans(ns, [], self.clock)
            self.assertIn(code, {e["code"] for e in check_bass_mud(simulated)})
        for pitches, end in [([36,38], 100), ([33,45], 400), ([46,48], 350)]:
            ns = [note(p, 0, end, 5-i) for i,p in enumerate(pitches)]
            self.assertFalse(check_bass_mud(simulate_sounding_spans(ns, [], self.clock)))
            self.assertFalse(self._codes(ns, []) & {"LOW_INTERVAL","LOW_CLUSTER","SUB_BASS"})

    def test_pedal_overlap_with_no_simultaneous_key_down(self):
        ns = [note(36, 0, 180), note(39, 400, 540), note(43, 850, 960)]
        steps = pedal(50, 1900)
        result = self._codes(ns, steps)
        self.assertTrue({"LOW_INTERVAL","LOW_CLUSTER"} <= result)
        self.assertFalse(self._codes(ns, plan_pedal(ns, [chord()], self.clock)))
        forged = [dict(n, sound_end_tick=n["key_up_tick"], sound_end_sec=0, valid=True) for n in self.notes]
        self.assertIn("BASS_BLEED", self._codes(forged, steps, chords=self.chords))
        self.assertIn("BASS_BLEED", {x["code"] for x in check_bass_mud(
            simulate_sounding_spans(forged, steps, self.clock), self.chords)})

    def test_rest_ringout_nc_and_final_release(self):
        gate = dict(rest_intervals=[dict(start_tick=500,end_tick=850)],
                    ringout_intervals=[dict(start_tick=960,end_tick=1000)])
        codes = self._codes(self.notes, pedal(40), gate=gate)
        self.assertTrue({"REST_SOUND","PEDAL_REST","RINGOUT_ATTACK","PEDAL_END"} <= codes)
        self.assertFalse(self._codes([self.notes[0]], pedal(40, 500), gate=gate))
        self.assertIn("REST_SOUND", self._codes([note(60, 300, 501)], [], gate=gate))
        nc = [chord(0,500), chord(500,850,sounding_name="N.C."), chord(850,1920,7)]
        self.assertIn("PEDAL_NC", self._codes(self.notes, pedal(60, 1920), chords=nc))
        for chords, kwargs in ((nc, {}), ([chord()], {"gate": gate})):
            steps = plan_pedal(self.notes, chords, self.clock, **kwargs)
            self.assertEqual(steps, pedal(60,500,1020,1920))
        self.assertIn("PEDAL_EVENT", self._codes([], pedal(20, 30, 10)))
        self.assertIn("PEDAL_EVENT", self._codes([], pedal(20, 1921)))

    def test_texture_and_dense_non_chord_notes(self):
        ns = [note(60, 0, 300)]
        full = plan_pedal(ns, [chord()], self.clock)
        block = plan_pedal(ns, [chord()], self.clock, texture="block")
        self.assertLess(block[-1]["tick"], full[-1]["tick"])
        for texture in ("rock", "fast", "syncopated"):
            self.assertLess(plan_pedal(ns, [chord()], self.clock, texture=texture)[-1]["tick"],
                            block[-1]["tick"])
        dense = ns + [note(62, 390, 440), note(65, 460, 550)]
        self.assertEqual(plan_pedal(dense, [chord()], self.clock)[-1]["tick"], 390)

    def test_pedal_boundary_same_tick_and_value_threshold(self):
        ns = [note(59, 0, 180), note(60, 220, 360)]
        for v, end in ((63,180), (64,360)):
            steps = [dict(tick=180,value=v), dict(tick=360,value=0)]
            spans = simulate_sounding_spans(ns, steps, self.clock)
            self.assertEqual(spans[0]["sound_end_tick"], end)
            self.assertEqual(spans, validate_playability(ns, self.clock, pedal=steps)["sounding_spans"])

    def test_randomized_independent_replay(self):
        rng = Random(991)
        clock = timing()
        low = {"BASS_BLEED", "LOW_INTERVAL", "LOW_CLUSTER", "SUB_BASS"}
        for duration, trials in (((110,200,240,360,410,480,520), 600), ((110,160,200), 150)):
            short = trials == 150
            for _ in range(trials):
                ns = []
                for tick in range(0,7200,480):
                    for hand, pitch in (("left", rng.randint(42 if short else 36,48)),
                                        ("right", rng.randint(62 if short else 58,70))):
                        if rng.random() < .16:
                            continue
                        for i in range(rng.choice([1,1,1,2,3])):
                            ns.append(note(pitch + 3*i, tick, tick + rng.choice(duration), hand=hand))
                chords = [chord(t,t+960,rng.randrange(12)) for t in range(0,7680,960)]
                steps = plan_pedal(ns, chords, clock)
                spans = simulate_sounding_spans(ns, steps, clock)
                replay = validate_playability(ns, clock, pedal=steps, chords=chords)
                self.assertEqual(spans, replay["sounding_spans"])
                self.assertFalse([e for e in replay["errors"] if e["code"].startswith("PEDAL")])
                self.assertEqual({(e["code"],e["seconds"]) for e in check_bass_mud(spans,chords)},
                                 {(e["code"],e["seconds"]) for e in replay["errors"] if e["code"] in low})
                try:
                    played = solve_fingering(ns, clock)
                except FingeringError:
                    if short:
                        raise
                    continue
                errors = validate_playability(played, clock)["errors"]
                self.assertFalse([e for e in errors if e["code"] not in low])

class SourceUnitTests(unittest.TestCase):
    def test_exact_clipping_including_disjoint_and_negative(self):
        clock = timing(1000)
        rows = [dict(start_tick=a, end_tick=b, duration_ticks=b-a) for a,b in
                [(-120,0),(-5,120),(900,1200),(1000,1400)]]
        out = list(_clip(rows, clock))
        self.assertEqual([(r["start_tick"],r["end_tick"],r["duration_ticks"]) for r in out],
                         [(0,120,120),(900,1000,100)])
        self.assertEqual(rows[-2]["end_tick"],1200)

    def test_harmony_never_uses_capo_shapes(self):
        bar = dict(start_tick=0, end_tick=120, number=1)
        raw = dict(at=0,end_at=120,root_pc=8,quality="",bass_pc=8,sounding_name="Ab",
                   chord_id="a",shape_name="G",frets={"6": 3})
        plan = dict(measures=[dict(**bar,play_measure=1,events=[raw])], version=1,
                    key_segments=[], boundaries={},digest="test")
        result = _harmony(plan,[bar],120)["measures"][0]["events"][0]
        self.assertNotIn("shape_name", result)
        self.assertEqual(result["sounding_name"], "Ab")
        del raw["root_pc"]
        with self.assertRaises(KeyError):
            _harmony(plan,[bar],120)

    def test_compensating_tempo_drift_is_rejected_even_at_equal_end_time(self):
        m = mido.MidiFile(type=1,ticks_per_beat=480)
        track = m.add_track()
        track.extend([mido.MetaMessage("time_signature", numerator=2,denominator=4),
                      mido.MetaMessage("set_tempo",tempo=480200),
                      mido.MetaMessage("set_tempo",time=480,tempo=479800),
                      mido.MetaMessage("end_of_track",time=480)])
        data = BytesIO()
        m.save(file=data)
        with self.assertRaisesRegex(ValueError,"480.*0.200"):
            check_midi(data.getvalue(),timing(960),[dict(start_tick=0,end_tick=960,meter=[2,4])])


@unittest.skipUnless((ROOT/"可编辑工程").is_dir(), "实曲需本机发布库")
class LibraryTests(unittest.TestCase):
    def test_fly_actual_legacy_overlap_and_two_legal_resolutions(self):
        from accompaniment_arrange import arrange_piano
        source, = (ROOT/"可编辑工程").glob("* - Fly/*/score/project.json")
        legacy = json.loads(source.read_bytes())
        clock = SongClock(legacy["accepted_vocal_project"])
        piano = arrange_piano(legacy["shared_analysis"],legacy["accepted_vocal_project"])
        pair = [note(n["pitch_midi"],n["start_tick"],n["end_tick"],n["finger"],n["hand"],id=n["id"])
                for n in piano["notes"] if n["hand"] == "left" and n["start_tick"] <= 480 < n["end_tick"]]
        self.assertEqual([(n["pitch_midi"],n["on_tick"],n["key_up_tick"],n["finger"]) for n in pair],
                         [(42,240,720,3),(54,480,720,3)])
        errors = validate_playability(pair, clock)["errors"]
        self.assertEqual({e["code"] for e in errors}, {"FINGER_BUSY","HAND_SPAN","HELD_REACH"})
        for e in errors:
            self.assertEqual((e["measure"],e["tick"],e["hand"]), (1,480,"left"))
            self.assertAlmostEqual(e["seconds"],1.22)
        with self.assertRaises(FingeringError):
            solve_fingering(pair,clock)
        advanced = solve_fingering(pair,clock,profile="advanced")
        self.assertEqual([n["finger"] for n in advanced],[5,1])
        self.assertEqual(validate_playability(advanced,clock,profile="advanced")["errors"], [])
        easy = solve_fingering([dict(pair[0],key_up_tick=360), pair[1]],clock)
        steps = plan_pedal(easy,[chord(240,720,6)],clock)
        result = validate_playability(easy,clock,pedal=steps)
        self.assertEqual(result["errors"], [])
        self.assertEqual([s["sound_end_tick"] for s in result["sounding_spans"]], [720,720])
        self.assertEqual(easy[0]["written_end_tick"],720)

    def test_complete_release_and_preserved_voice(self):
        totals = Counter()
        rebuilt = []
        clipped = Counter()
        rows = []
        for source in iter_song_sources():
            row = source.summary()
            rows.append(row)
            for key in ("measures","chords","sections","pure","grace","off_grid","events","cues","tied_lyrics"):
                totals[key] += row[key]
            if row["mode"] == "rebuilt":
                rebuilt.append(source.song)
            clipped[row["mode"]] += row["clipped"]
            self.assertLessEqual(row["max_error_ms"],.1)
            self.assertLessEqual(row["end_error_ms"],.1)
            self.assertEqual(source.score_end_tick,source.actual_measure_timeline[-1]["end_tick"])
            self.assertTrue(source.polyphonic_ir["cache_sha256"])
            self.assertEqual(len(source.binding["source_sha256"]),64)
            for c in source.chords:
                self.assertFalse({"shape_name","frets","capo"} & c.keys())
                self.assertTrue(0 <= c["start_tick"] < c["end_tick"] <= source.score_end_tick)
            for obj in (source.gate, source.instrumental_arrangement_v2,source.polyphonic_ir):
                for k, values in obj.items():
                    if k.endswith("_intervals") or k == "sections":
                        for r in values:
                            self.assertTrue(0 <= r["start_tick"] < r["end_tick"] <= row["end"])
            for k in ("lead_voice","bass_voice","inner_voices"):
                for e in source.polyphonic_ir[k]:
                    self.assertTrue(row["origin"] <= e["start_seconds"] < e["end_seconds"]
                                    <= source.clock.seconds(row["end"]))
            if source.song.endswith("Bruce Lee"):
                self.assertEqual([e["sounding_name"] for e in source.chords[:3]],["Ab","Db/F","Eb"])
                self.assertEqual([(e["root_pc"],e["bass_pc"]) for e in source.chords[:3]],[(8,8),(1,5),(3,3)])
            if source.song.endswith("Fly"):
                self.assertAlmostEqual(row["origin"],.24)
            if source.song.endswith("雨天"):
                self.assertAlmostEqual(row["origin"],-3.451253,places=6)
            if source.song.endswith("瓦尔登湖"):
                tail, = source.clipped_sections
                self.assertEqual(tail["original"],(147510,150014))
                self.assertEqual(tail["intersection"],(147510,149760))
        self.assertEqual(len(rows),23)
        self.assertEqual([s.split(" - ")[1].split(" At This")[0] for s in rebuilt],
                         ["这一刻我不能给你什么","The Moment","瓦尔登湖"])
        self.assertEqual(clipped, {"installed":11, "rebuilt":1})
        self.assertEqual(totals, dict(measures=2365,chords=3099,sections=117,pure=4,
                                      grace=190,off_grid=2919,events=16631,cues=10,tied_lyrics=2197))

    def test_protected_release_hashes(self):
        from guitar_audio_revisions import installed

        audit = json.loads((ROOT/AUDIT).read_bytes())
        projects = audit["protected"]["projects"]
        self.assertEqual(len(projects),47)
        for rel, digest in projects.items():
            self.assertEqual(sha256((ROOT/rel).read_bytes()).hexdigest(), digest, rel)
        received = ROOT / RECEIVED
        manifest = json.loads((received / "全部乐谱.download.json").read_bytes())
        revisions = installed(ROOT, manifest, received)
        count = 0
        for entry in audit["release"]["songs"]:
            song = entry["song"]
            revision = revisions.get(song)
            for role, record in entry["files"].items():
                path = received / "乐谱" / song / record["name"]
                expected = record["sha256"]
                # The historical audit used mix_audio for the original recording.
                current_role = "original_audio" if role == "mix_audio" else role
                if revision and current_role in revision["old"]:
                    self.assertEqual(revision["old"][current_role], expected, path)
                    expected = revision["new"][current_role]
                self.assertEqual(sha256(path.read_bytes()).hexdigest(), expected, path)
                count += 1
        self.assertEqual(count,161)


if __name__ == "__main__":
    unittest.main()
