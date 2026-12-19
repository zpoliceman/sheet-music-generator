"""Round 1 regression tests. Run this module with --library for the read-only 23-song audit."""
import copy
from functools import partial
import itertools
import json
from pathlib import Path
import sys
import time
import unittest

import numpy as np


TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
from regression_songs import SONGS
from harmony_v2_planner import _progression_integral, legal_templates, plan_song_harmony_v2 as decode_harmony, resolve_bars
from harmony_v2_theory import acoustic_evidence, key_model


LIBRARY = TOOLS.parents[1] / "可编辑工程"
PC_NAMES = "C Db D Eb E F F# G Ab A Bb B".split()
BOUNDARY_KEYS = ("first_sounding_measure", "first_full_vocal_measure", "last_sounding_measure")
# Discovery calls this module directly. Exercise the same root-position decoder
# as test_harmony_v2_round2.round1_pass1, including in the standalone library audit.
plan_song_harmony_v2 = partial(decode_harmony, enable_coupling=False, enable_color=False)


def library_sources():
    sources = {}
    # This regression targets the original 23 projects. Independent releases
    # have a different folder layout and their own replay tests.
    audit = LIBRARY.parent/'maintained/Stage4b_正式发布审计.json'
    cohort = json.loads(audit.read_bytes())['release']['songs']
    for folder in sorted(LIBRARY/row['song'] for row in cohort):
        if folder.is_dir():
            paths = list(folder.glob("*/score/project.json"))
            if len(paths) != 1:
                raise ValueError(f"{folder.name} 有 {len(paths)} 个可编辑工程，预期为 1")
            sources[folder.name] = paths[0]
    return sources


def load_source(source):
    project = json.loads(source.read_bytes())
    plan_path = source.parent / "guitar" / "repeat_plan.json"
    repeat = json.loads(plan_path.read_bytes()) if plan_path.exists() else None
    return project, repeat


def boundary_events(plan):
    by_number = {m["play_measure"]: m for m in plan["measures"]}
    result = []
    for key in BOUNDARY_KEYS:
        number = plan["boundaries"][key]
        if number is None:
            result.append((None, None))
        else:
            events = by_number[number]["events"]
            result.append((number, events[-1] if key == "last_sounding_measure" else events[0]))
    return result


def check_measure_events(plan):
    """Audit every decoded bar, including unvoiced pickups and trailing silence."""
    previous_end = None
    for index, measure in enumerate(plan["measures"], start=1):
        start = measure["start_tick"]
        stop = measure["end_tick"]
        if (index != measure["play_measure"] or stop <= start
                or (previous_end is not None and previous_end != start)):
            raise ValueError(f"第 {index} 小节的次序或起止时间错误")
        previous_end = stop
        if not 0 <= measure["confidence"] <= 1:
            raise ValueError(f"第 {index} 小节的置信度超界")
        events = measure["events"]
        if events:
            template = (events[0]["at"], *(e["end_at"] for e in events))
            if template not in legal_templates(measure) or any(
                    a["end_at"] != b["at"] for a, b in zip(events, events[1:])):
                raise ValueError(f"第 {index} 小节和弦槽位未按拍号覆盖全小节")
        for event in events:
            if event["bass_pc"] != event["root_pc"] or not 0 <= event["root_pc"] < 12:
                raise ValueError(f"第 {index} 小节原位根音或低音错误")
            if not np.isfinite(list(event["score_breakdown"].values())).all():
                raise ValueError(f"第 {index} 小节选中和弦的得分不是有限数值")


def chroma(tones):
    return [float(pc in tones) for pc in range(12)]


def window(start, end, root=0, rms=0.1, bass=None):
    triad = chroma((root, (root + 4) % 12, (root + 7) % 12))
    return dict(start_tick=start, end_tick=end, decoding_chroma=triad, harmonic_mid_chroma=triad,
                bass_chroma=chroma([] if bass is None else [bass]), accompaniment_rms=rms)


def project_with(windows, count=1):
    bars = [dict(number=i + 1, start_tick=1920 * i, end_tick=1920 * (i + 1),
                 start_seconds=2. * i, end_seconds=2. * (i + 1), meter=[4, 4], pickup=False)
            for i in range(count)]
    timing = dict(meter=[4, 4], measure_timeline=bars)
    notation = dict(ppq=480, key=dict(tonic_pc=0, mode="major"), key_segments=[])
    return dict(accepted_vocal_project=dict(timing=timing, notation=notation, quantized_notes=[],
                                            inputs=dict(mix_audio_sha256="synthetic")),
                shared_analysis=dict(harmony_windows=windows, timing=timing, sections=[]),
                arrangements=dict(guitar=dict(notes=[])))


class AcousticAndGrammarTests(unittest.TestCase):
    def test_partial_source_recovers_exact_external_bars(self):
        project = project_with([], count=2)
        vocal = project["accepted_vocal_project"]
        vocal["statistics"] = {"measure_count": 2}
        vocal["timing"]["measure_timeline"].pop()
        timeline = [dict(number=1, start_tick=0, end_tick=240, pickup=True, meter=[4, 4]),
                    dict(number=2, start_tick=240, end_tick=1680, pickup=False, meter=[6, 8])]
        original = copy.deepcopy(project)
        rows = resolve_bars(project, {"actual_measure_timeline": timeline})
        self.assertEqual([(r["start_tick"], r["end_tick"], r["meter"], r["pickup"]) for r in rows],
                         [(0, 240, "4/4", True), (240, 1680, "6/8", False)])
        self.assertEqual(project, original)

    def test_modulation_inside_measure_uses_local_scale_degrees(self):
        project = project_with([window(0, 2880, 0, bass=0), window(2880, 5760, 2, bass=2)], count=3)
        project["accepted_vocal_project"]["notation"]["key_segments"] = [
            dict(start_tick=2880, key=dict(tonic_pc=2, mode="major"))]
        events = plan_song_harmony_v2(project)["measures"][1]["events"]
        self.assertEqual([(e["at"], e["harmonic_tonic_pc"], e["sounding_name"], e["degree"]) for e in events],
                         [(0, 0, "C", "I"), (960, 2, "D", "I")])

    def test_relative_minor_center(self):
        progression = (9, 2, 4, 9, 5, 2, 4, 9)
        windows = []
        for i, root in enumerate(progression):
            w = window(i * 1920, (i + 1) * 1920, root, bass=root)
            if root in (9, 2):
                tones = chroma((root, (root + 3) % 12, (root + 7) % 12))
                w.update(decoding_chroma=tones, harmonic_mid_chroma=tones)
            windows.append(w)
        plan = plan_song_harmony_v2(project_with(windows, count=len(progression)))
        key, = plan["key_segments"]
        self.assertEqual((key["original_key"], key["harmonic_key"]), ("C:major", "A:minor"))
        self.assertEqual(plan["measures"][-1]["events"][-1]["degree"], "i")

    def test_strong_dominant_can_end_song(self):
        roots = (0, 0, 0, 5, 7)
        project = project_with([window(i * 1920, (i + 1) * 1920, r, bass=r) for i, r in enumerate(roots)],
                               count=len(roots))
        self.assertEqual(plan_song_harmony_v2(project)["measures"][-1]["events"][-1]["degree"], "V")

    def test_silent_and_extremely_weak_windows_have_zero_audio_weight(self):
        project = project_with([window(i*480, (i+1)*480, bass=0, rms=energy)
                                for i, energy in enumerate([0.1, 0.1, 0.1, 1e-12, 0.0])])
        evidence = acoustic_evidence(project)
        self.assertGreater(evidence.confidence[0], 0.0)
        np.testing.assert_array_equal(evidence.confidence[-2:], [0., 0.])
        np.testing.assert_array_equal(evidence.confidence[-2:, None] * evidence.scores[-2:], 0.)

    def test_missing_bass_and_stale_candidate_scores(self):
        rows = [window(0, 480, root=2), window(480, 960, root=5)]
        rows[1]["bass_chroma"] = [1e-9] * 12
        project = project_with(rows)
        before = acoustic_evidence(project)
        np.testing.assert_array_equal(before.bass_pc, [-1, -1])
        for row in rows:
            row["candidates"] = [dict(root_pc=0, quality="m", score=1e20)]
            row["selected"] = row["candidates"][0]
        after = acoustic_evidence(project)
        np.testing.assert_array_equal(before.scores, after.scores)
        np.testing.assert_array_equal(before.confidence, after.confidence)
        states = key_model(0, "major").states
        indices = {(s.root_pc, s.quality): i for i, s in enumerate(states)}
        # Moving the entire spectrum by three semitones must move every score by three.
        for (pc, quality), i in indices.items():
            self.assertAlmostEqual(before.scores[0, i], before.scores[1, indices[(pc+3) % 12, quality]])

    def test_event_separates_bass_observation_from_planned_root_position(self):
        p = project_with([window(0, 1920, root=2)])
        p["accepted_vocal_project"]["notation"]["key"]["tonic_pc"] = 2
        event, = plan_song_harmony_v2(p)["measures"][0]["events"]
        self.assertIsNone(event["observed_bass_pc"])
        self.assertEqual((event["root_pc"], event["bass_pc"], event["sounding_name"]), (2, 2, "D"))

    def test_transposition_preserves_core_and_secondary_function_costs(self):
        for tonic in range(12):
            model = key_model(tonic, "major")
            states = {((s.root_pc-tonic) % 12, s.quality): (i, s) for i, s in enumerate(model.states)}
            for pc in range(12):
                for quality in ("", "m"):
                    self.assertIn((pc, quality), states)
            for pc, quality, degree in ((0,"","I"), (2,"m","ii"), (4,"m","iii"),
                                        (5,"","IV"), (7,"","V"), (9,"m","vi")):
                i, state = states[pc, quality]
                self.assertEqual(state.degree, degree)
                self.assertEqual(model.prior[i], 0.)
            for pc, quality, degree, target in ((2,"","V/V","V"), (4,"","V/vi","vi"),
                                                (11,"m7b5","iiø7/vi","V/vi"), (9,"","V/ii","ii"),
                                                (7,"m","v/ii","V/ii"), (5,"m","iv","I"),
                                                (8,"","bVI","bVII")):
                current, state = states[pc, quality]
                self.assertEqual((state.degree, state.target), (degree, target))
                successor = next(i for i, s in enumerate(model.states) if s.degree == target)
                self.assertGreater(model.transition[current, successor], model.transition[current, current])
            self.assertEqual(states[10, ""][1].degree, "bVII")
        minor = key_model(9, "minor")
        diatonic = {s.degree for i, s in enumerate(minor.states) if minor.prior[i] == 0.}
        self.assertTrue({"i", "bIII", "iv", "v", "V", "bVI", "bVII"} <= diatonic)

    def test_legal_change_points_with_variable_length_and_pickup(self):
        cases = {
            ("4/4", 1920): {(0, 1920), (0, 960, 1920), (0, 1440, 1920), (0, 480, 960, 1920)},
            ("4/8", 960): {(0, 960), (0, 480, 960)},
            ("3/4", 1440): {(0, 1440), (0, 960, 1440)},
            ("6/8", 1440): {(0, 1440), (0, 720, 1440)},
        }
        for (meter, duration), expected in cases.items():
            bar = dict(start_tick=720, end_tick=720+duration, meter=meter, pickup=False)
            with self.subTest(meter=meter):
                self.assertEqual({tuple(t) for t in legal_templates(bar)}, expected)
        for meter, duration, pickup in (("4/4", 10080, False), ("2/4", 960, False), ("4/4", 300, True)):
            bar = dict(start_tick=120, end_tick=120+duration, meter=meter, pickup=pickup)
            templates = legal_templates(bar)
            self.assertIn((0, duration), templates)
            for points in templates:
                self.assertEqual((points[0], points[-1]), (0, duration))
                self.assertEqual(list(points), sorted(set(points)))
                self.assertTrue(all(offset % 480 == 0 for offset in points[1:-1]))

    def test_equal_duration_integration_is_invariant_to_observation_splitting(self):
        results = []
        for resolution in (1920, 480, 120):
            project = project_with([window(t, t+resolution, bass=0)
                                    for t in range(0, 5760, resolution)], count=3)
            original = copy.deepcopy(project)
            plan = plan_song_harmony_v2(project)
            self.assertEqual(project, original)
            middle = plan["measures"][1]
            self.assertEqual([(e["at"], e["end_at"], e["degree"]) for e in middle["events"]],
                             [(0, 1920, "I")])
            results.append(middle["events"][0]["score_breakdown"]["audio"])
        np.testing.assert_allclose(results, results[0], rtol=1e-6)

    def test_midphrase_three_chords_and_ranked_alternatives(self):
        # On the middle bar, a quarter-note F, a quarter-note G and two beats of C.
        intervals = [(0, 1920, 0), (1920, 2400, 5), (2400, 2880, 7), (2880, 5760, 0)]
        p = project_with([window(a, b, root=r, bass=r) for a, b, r in intervals], count=3)
        plan = plan_song_harmony_v2(p, top_k=3)
        middle = plan["measures"][1]["events"]
        self.assertEqual([(e["at"], e["degree"]) for e in middle], [(0, "IV"), (480, "V"), (960, "I")])
        paths = plan["phrase_candidates"][0]["paths"]
        self.assertEqual(len(paths), 3)
        scores = [path["score"] for path in paths]
        self.assertEqual(scores, sorted(scores, reverse=True))
        labels = [tuple((e["at"], e["root_pc"], e["quality"]) for e in path["events"]) for path in paths]
        self.assertEqual(len(set(labels)), 3)
        expected = tuple((e["at"], e["root_pc"], e["quality"]) for m in plan["measures"] for e in m["events"])
        self.assertEqual(labels[0], expected)

    def test_locked_instrumental_melody_and_vocal_ornaments(self):
        p = project_with([window(0, 5760, bass=0)], count=3)
        guitar = p["arrangements"]["guitar"]
        melody = dict(id="played-note", start_tick=1920, end_tick=3840, pitch_midi=64, role="harmony")
        guitar["notes"] = [melody]

        def middle_melody_score():
            event, = plan_song_harmony_v2(p)["measures"][1]["events"]
            self.assertEqual((event["root_pc"], event["quality"]), (0, ""))
            return event["score_breakdown"]["melody"]

        self.assertEqual(middle_melody_score(), 0.)
        guitar["configuration"] = {"locked_note_ids": ["played-note"]}
        instrument_score = middle_melody_score()
        self.assertGreater(instrument_score, 0.)
        guitar["configuration"] = {}
        melody["role"] = "instrumental_melody"
        self.assertAlmostEqual(middle_melody_score(), instrument_score)
        # Sung pitches take priority in this interval. Its grace note cannot mask the guitar.
        vocal = p["accepted_vocal_project"]["quantized_notes"]
        vocal.append(dict(start_tick=1920, end_tick=3840, pitch_midi=64, grace=True))
        self.assertAlmostEqual(middle_melody_score(), instrument_score)
        vocal[0]["grace"] = False
        sung_score = middle_melody_score()
        self.assertGreater(sung_score, instrument_score)
        guitar["notes"] = []
        self.assertAlmostEqual(middle_melody_score(), sung_score)
        vocal[0].update(start_tick=1980, end_tick=2100)
        self.assertLess(middle_melody_score(), sung_score * 120/1920)

    def test_progression_bonus_requires_two_previous_sounding_chords(self):
        bars = [0, 480, 960, 1440]
        segment = [dict(start_tick=0, end_tick=1440, mode="major", tonic_pc=0)]
        model = key_model(0, "major")
        vi = next(i for i, state in enumerate(model.states) if state.degree == "vi")

        def bonus(second_root, middle_rms):
            row = window(960, 1440, root=9, bass=9)
            row["decoding_chroma"] = row["harmonic_mid_chroma"] = chroma((9, 0, 4))
            p = project_with([window(0, 480, bass=0), window(480, 960, root=second_root,
                                                             bass=second_root, rms=middle_rms), row])
            accrued = _progression_integral(acoustic_evidence(p), segment, bars)
            return accrued[-1, vi] - accrued[-2, vi]

        self.assertGreater(bonus(7, .1), 0.)  # I, V, vi
        self.assertEqual(bonus(5, .1), 0.)    # I, IV, vi
        self.assertEqual(bonus(7, 0.), 0.)    # A silent middle window breaks the template.


@unittest.skipUnless(SONGS, "未配置本机回归曲库")
class RealProjectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sources = library_sources()
        cls.plans = {}

    def song(self, name):
        if name not in self.plans:
            path = self.sources[SONGS[name]]
            project, repeat = load_source(path)
            original_notation = copy.deepcopy(project["accepted_vocal_project"]["notation"])
            self.plans[name] = plan_song_harmony_v2(project, repeat_plan=repeat)
            self.assertEqual(project["accepted_vocal_project"]["notation"], original_notation)
            check_measure_events(self.plans[name])
        return self.plans[name]

    def test_eb_opening_vocal_cadence_and_chorus_colours(self):
        plan = self.song("eb_chorus")
        boundaries = boundary_events(plan)
        self.assertEqual(boundaries[1][0], 10)
        self.assertTrue(all((e["root_pc"], e["quality"], e["degree"]) == (3, "", "I")
                            for _, e in boundaries), boundaries)
        chorus_ranges = [(18, 33), (42, 57), (64, 79)]
        colours = set()
        has_secondary_resolution = False
        for first, last in chorus_ranges:
            run = [(e["root_pc"], e["quality"]) for m in plan["measures"]
                   if first <= m["play_measure"] <= last for e in m["events"]]
            colours.update(run)
            run = [label for label, _ in itertools.groupby(run)]
            has_secondary_resolution |= any(run[i:i+3] == [(10, "m"), (0, ""), (5, "m")]
                                            for i in range(len(run)-2))
        self.assertIn((5, "m"), colours)
        self.assertIn((8, "m"), colours)
        self.assertTrue(has_secondary_resolution, "副歌中应保留 Bbm → C → Fm 的解决")

    def test_opening_and_sounding_c_major_coda(self):
        plan = self.song("c_coda")
        start, _, end = boundary_events(plan)
        self.assertEqual((start[0], start[1]["root_pc"], start[1]["degree"]), (1, 4, "IV"))
        self.assertEqual(end[0], 73)
        self.assertEqual(plan["measures"][-1]["play_measure"], 74)
        self.assertEqual(plan["measures"][-1]["events"], [])
        late = [m for m in plan["measures"] if 51 <= m["play_measure"] <= 73]
        self.assertEqual(len(late), 23)
        self.assertTrue(all((m["harmonic_tonic_pc"], m["harmonic_mode"]) == (0, "major") for m in late))
        all_g = [bool(m["events"]) and all(e["root_pc"] == 7 for e in m["events"]) for m in late]
        longest = max((sum(1 for _ in group) for is_g, group in itertools.groupby(all_g) if is_g), default=0)
        self.assertLess(longest, 20)
        self.assertGreaterEqual(len({e["root_pc"] for m in late for e in m["events"]}), 3)

    def test_modulation_and_outro(self):
        plan = self.song("modulation")
        measures = plan["measures"]
        self.assertEqual(len(measures), 60)
        bar = next(m for m in measures if m["play_measure"] == 43)
        self.assertEqual((bar["start_tick"], bar["harmonic_tonic_pc"], bar["harmonic_mode"]),
                         (80640, 2, "major"))
        self.assertEqual((bar["events"][0]["root_pc"], bar["events"][0]["degree"]), (2, "I"))
        outro = [e for m in measures[-8:] for e in m["events"]]
        duration = lambda e: e["end_at"] - e["at"]
        gm_ticks = sum(duration(e) for e in outro if (e["root_pc"], e["quality"]) == (7, "m"))
        self.assertLess(gm_ticks, sum(map(duration, outro)) / 2)

    def test_relative_key_changes_harmonic_coordinates(self):
        plan = self.song("relative_key")
        segment, = plan["key_segments"]
        self.assertEqual((segment["original_tonic_pc"], segment["original_mode"]), (3, "major"))
        self.assertIn((segment["tonic_pc"], segment["mode"]), [(1, "major"), (10, "minor")])
        model = key_model(segment["tonic_pc"], segment["mode"])
        core = {s.degree for i, s in enumerate(model.states) if model.prior[i] == 0}
        events = [e for m in plan["measures"] for e in m["events"]]
        core_ticks = sum(e["end_at"] - e["at"] for e in events if e["degree"] in core)
        self.assertGreater(core_ticks, .5 * sum(e["end_at"] - e["at"] for e in events))

    def test_real_projection_mixed_meter_and_ritardando(self):
        short_bars = self.song("mixed_4_8")["measures"]
        self.assertEqual(len(short_bars), 52)
        self.assertIn(("4/8", 960), {(m["meter"], m["end_tick"] - m["start_tick"]) for m in short_bars})
        compound_bars = self.song("mixed_6_8")["measures"]
        self.assertEqual(len(compound_bars), 257)
        self.assertSetEqual({m["meter"] for m in compound_bars}, {"3/4", "6/8"})
        last_bar = self.song("ritardando")["measures"][-1]
        self.assertEqual(last_bar["end_tick"] - last_bar["start_tick"], 10080)


def run_library():
    """Print one audit row per project, continue after errors, and fail the process on a violation."""
    sources = library_sources()
    totals = [0, 0, 0]
    errors = []
    load_total = decode_total = 0.
    started = time.perf_counter()
    print("工程\t读取(ms)\t解码(ms)\t原标注→和声中心\t前奏首 / 唱首 / 有声尾")
    for title, path in sources.items():
        try:
            before = time.perf_counter()
            project, repeat = load_source(path)
            ready = time.perf_counter()
            plan = plan_song_harmony_v2(project, repeat_plan=repeat)
            ended = time.perf_counter()
            load_total += ready - before
            decode_total += ended - ready
            check_measure_events(plan)
            keys = []
            for s in plan["key_segments"]:
                orig = PC_NAMES[s["original_tonic_pc"]] + ("m" if s["original_mode"] == "minor" else "")
                new = PC_NAMES[s["tonic_pc"]] + ("m" if s["mode"] == "minor" else "")
                keys.append(f"{orig}→{new}")
            labels = []
            for i, (number, e) in enumerate(boundary_events(plan)):
                if e:
                    labels.append(f"{number}:{e['sounding_name']}({e['degree']})")
                    measure = plan["measures"][number-1]
                    tonic = "i" if measure["harmonic_mode"] == "minor" else "I"
                    totals[i] += e["degree"] == tonic and e["root_pc"] == measure["harmonic_tonic_pc"]
                else:
                    labels.append("—")
            print(f"{title}\t{(ready-before)*1000:.1f}\t{(ended-ready)*1000:.1f}\t"
                  f"{', '.join(keys)}\t{' / '.join(labels)}", flush=True)
            if ended - ready > 1.5:
                errors.append(f"{title} 解码超过 1.5 秒")
        except Exception as exc:
            errors.append(f"{title}: {type(exc).__name__}: {exc}")
    elapsed = time.perf_counter() - started
    if len(sources) != 23 or elapsed >= 30:
        errors.append(f"全库 {len(sources)} 首，墙钟耗时 {elapsed:.3f} 秒")
    print(f"共 {len(sources)} 首，前奏首/唱首/有声尾归主 {totals}；"
          f"读取 {load_total:.3f}s，解码 {decode_total:.3f}s，全库墙钟 {elapsed:.3f}s。")
    print("异常", errors)
    return bool(errors)


if __name__ == "__main__":
    if sys.argv[1:] == ["--library"]:
        raise SystemExit(run_library())
    unittest.main()
