"""Round 2 harmonic decoding, melodic recurrence and performance regressions."""
from collections import defaultdict
from functools import partial
from itertools import combinations
import sys
from pathlib import Path
from time import perf_counter
import unittest
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
from harmony_v2_planner import (
    _boundary_weights, _melodic_fit, legal_templates, plan_song_harmony_v2, resolve_bars,
)
from harmony_v2_color import refine_harmony_colors_and_bass
from guitar_variable_repeat import measure_timeline
from harmony_v2_coupling import find_melodic_repeats
from harmony_v2_theory import QUALITIES, acoustic_evidence, key_model, pitch_name
import test_harmony_v2_round1 as round1
from regression_songs import SONGS
from test_harmony_v2_round1 import library_sources, load_source, project_with


BAR = 1920
TRIADS = {"": (0, 4, 7), "m": (0, 3, 7), "sus4": (0, 5, 7)}


def round1_pass1():
    """Run the original regression module against its original root-position API.

    python -B -m unittest test_harmony_v2_round2.round1_pass1 test_harmony_v2_round2
    """
    class FirstPassSuite(unittest.TestSuite):
        def run(self, result, debug=False):
            first_pass = partial(plan_song_harmony_v2, enable_coupling=False, enable_color=False)
            with patch.object(round1, "plan_song_harmony_v2", first_pass):
                return super().run(result, debug)

    return FirstPassSuite(unittest.defaultTestLoader.loadTestsFromModule(round1))


def spectrum(root, amounts):
    bins = [0.] * 12
    for interval, level in amounts.items():
        bins[(root + interval) % 12] = level
    return bins


def observation(start, end, root, quality="", *, bass=None, tones=None, rms=.10):
    tones = tones if tones is not None else dict.fromkeys(TRIADS[quality], 1.)
    chroma = spectrum(root, tones)
    return dict(start_tick=start, end_tick=end, decoding_chroma=chroma, harmonic_mid_chroma=chroma,
                bass_chroma=spectrum(0, {root: 1.} if bass is None else bass), accompaniment_rms=rms)


def fixture(windows, count, tonic=0):
    p = project_with(windows, count)
    p["accepted_vocal_project"]["notation"]["key"]["tonic_pc"] = tonic
    return p


def note(start, duration, pitch):
    return dict(start_tick=start, end_tick=start + duration, pitch_midi=pitch)


def pass_one(p):
    return plan_song_harmony_v2(p, enable_coupling=False, enable_color=False)


def labels(plan, bar):
    return [(e["at"], e["sounding_name"]) for e in plan["measures"][bar-1]["events"]]


class SystemicScoringTests(unittest.TestCase):
    def test_minor_final_weights_and_secondary_half_diminished_resolution(self):
        minor, _ = _boundary_weights(9, "minor")
        for j, value in ((9*4, .78), (9*4+1, 1.), (4*4+2, 0.)):
            self.assertAlmostEqual(minor[j], value)
        model = key_model(0, "major")
        j = 11*4+3
        self.assertAlmostEqual(model.prior[j], -.42)
        for successor, expected in ((4*4, .30), (9*4+1, .05), (7*4, -.45)):
            self.assertAlmostEqual(model.transition[j, successor], expected)

    def test_picardy_third_in_a_minor_key_ends_on_the_parallel_major_tonic(self):
        progression = [(9, "m"), (2, "m"), (4, ""), (9, "m")] * 2 + [(2, "m"), (4, ""), (9, "")]
        p = fixture([observation(i*BAR, (i+1)*BAR, root, quality)
                     for i, (root, quality) in enumerate(progression)], len(progression), tonic=9)
        p["accepted_vocal_project"]["notation"]["key"]["mode"] = "minor"
        plan = plan_song_harmony_v2(p)
        event, = plan["measures"][-1]["events"]
        self.assertEqual((event["harmonic_mode"], event["degree"], event["function"],
                          event["root_pc"], event["bass_pc"], event["quality"]),
                         ("minor", "I", "T", 9, 9, ""))

        self.assertEqual(event["score_breakdown"]["theory"], 0.)
        # Release the last chord halfway through the bar. Silence must not
        # introduce a new minor tonic after the sounding major third.
        p["shared_analysis"]["harmony_windows"][-1]["end_tick"] -= 960
        self.assertEqual(labels(plan_song_harmony_v2(p), len(progression)), [(0, "A")])

    def test_confidence_dip_alone_does_not_cut_the_bar_before_the_cadence(self):
        p = fixture([observation(0, BAR, 0), observation(BAR, BAR+960, 7),
                     observation(BAR+960, 2*BAR, 7, rms=.003), observation(2*BAR, 3*BAR, 0)], 3)
        p["accepted_vocal_project"]["quantized_notes"] = [note(0, 480, 64), note(BAR, 960, 71),
                                                          note(BAR+960, 960, 72)]
        evidence = acoustic_evidence(p)
        self.assertTrue(evidence.active[2])
        self.assertLess(evidence.confidence[2], .1 * evidence.confidence[1])
        self.assertEqual(evidence.scores[1].tolist(), evidence.scores[2].tolist())
        self.assertEqual(labels(pass_one(p), 2), [(0, "G")])

    def test_suspension_is_a_dominant_with_a_consonant_tonic_melody(self):
        self.assertEqual(QUALITIES, ("", "m", "sus4", "m7b5"))
        j = 7 * 4 + 2
        for mode, cost in (("major", .22), ("minor", .24)):
            model = key_model(0, mode)
            self.assertEqual(len(model.states), 48)
            self.assertEqual((model.states[j].degree, model.states[j].function, model.states[j].target),
                             ("Vsus4", "D", "V"))
            self.assertAlmostEqual(model.prior[j], -cost)
            self.assertEqual(model.states[2].function, "chromatic")
            self.assertEqual(model.prior[2], -1.)
        major = key_model(0, "major")
        for target, expected in ((5*4, -.22), (7*4, .26), (0, .14), (9*4+1, .14)):
            self.assertAlmostEqual(major.transition[j, target], expected)
        self.assertAlmostEqual(_melodic_fit()[0, j], .47)
        p = fixture([observation(0, BAR, 0), observation(BAR, 2*BAR, 7, tones={0: 1., 5: 1.}),
                     observation(2*BAR, 3*BAR, 0)], 3)
        p["accepted_vocal_project"]["quantized_notes"] = [note(0, 480, 64), note(BAR, BAR, 60)]
        self.assertEqual(labels(pass_one(p), 2), [(0, "Gsus4")])

    def test_major_inversion_beats_false_half_diminished_and_triggers_half_bar_cut(self):
        p = fixture([observation(0, BAR, 6, bass={10: 1.})], 1, tonic=11)
        scores, = acoustic_evidence(p).scores
        self.assertGreater(scores[6*4], scores[10*4+3])  # F#/A# vs A# half-diminished
        p = fixture([observation(0, BAR+960, 4), observation(BAR+960, 2*BAR, 11, bass={3: 1.}),
                     observation(2*BAR, 3*BAR, 4)], 3, tonic=4)
        self.assertEqual(labels(pass_one(p), 2), [(0, "E"), (960, "B")])

    def test_borrowed_minor_subdominant_wins_full_bar_with_minor_third(self):
        p = fixture([observation(0, BAR, 3), observation(BAR, 2*BAR, 8, "m"),
                     observation(2*BAR, 3*BAR, 3)], 3, tonic=3)
        event, = pass_one(p)["measures"][1]["events"]
        self.assertEqual((event["sounding_name"], event["degree"]), ("Abm", "iv"))
        cost = key_model(3, "major").prior[8*4+1]
        self.assertAlmostEqual(event["score_breakdown"]["theory"],
                               cost * (.55 + .35*4) * (1 - .45*event["confidence"]))


def recurring_project():
    """Three clear models, a noisy transposed occurrence, then a reharmonization."""
    windows, notes = [], []
    melody = ((0, 4, 7), (5, 9, 5), (9, 5, 0), (11, 7, 2))
    progression = ((0, ""), (2, "m"), (5, ""), (7, ""))
    for occurrence in range(5):
        tonic = 0 if occurrence < 3 else 2
        for offset, ((root, quality), pitches) in enumerate(zip(progression, melody)):
            start = (4*occurrence + offset) * BAR
            if occurrence == 3 and offset == 1:
                # Pitch-uniform, bassless accompaniment provides no chord discrimination.
                w = observation(start, start+BAR, 0, bass={}, tones=dict.fromkeys(range(12), 1.))
            elif occurrence == 4 and offset == 1:
                w = observation(start, start+BAR, tonic+5, "m")
            else:
                w = observation(start, start+BAR, tonic+root, quality)
            windows.append(w)
            notes.extend(note(start+i*480, 480, 60+tonic+pc) for i, pc in enumerate(pitches))
    windows.append(observation(20*BAR, 21*BAR, 2))
    p = fixture(windows, 21)
    vocal = p["accepted_vocal_project"]
    vocal["notation"]["key_segments"] = [dict(start_tick=12*BAR, key=dict(tonic_pc=2, mode="major"))]
    vocal["quantized_notes"] = notes
    return p


class MelodicCouplingTests(unittest.TestCase):
    def test_pickup_shift_tolerance_meter_and_vocal_activity_gates(self):
        p = recurring_project()
        times = p["accepted_vocal_project"]["timing"]["measure_timeline"][:4]
        bars = [dict(b, play_measure=i+1, meter="4/4") for i, b in enumerate(times)]
        keys = [dict(start_tick=0, end_tick=4*BAR, tonic_pc=0)]
        bounds = dict(first_sounding_measure=1, last_sounding_measure=4)
        notes = [note(i*BAR + k*480 + (240 if i >= 2 else 0), 480, 60 + pc)
                 for i in range(4) for k, pc in enumerate(((0, 4), (2, 7))[i % 2])]
        peers, links = find_melodic_repeats(bars, notes, keys, bounds)
        self.assertEqual([(l["start_measure"], l["peer_start_measure"], l["length"]) for l in links],
                         [(1, 3, 2)])
        self.assertEqual({m: set(others) for m, others in peers.items()}, {1: {3}, 2: {4}, 3: {1}, 4: {2}})
        self.assertEqual(find_melodic_repeats(bars, [dict(n, grace=True) for n in notes], keys, bounds),
                         ({}, []))
        # One sustained note in each two-bar span provides coverage but too few attacks.
        self.assertEqual(find_melodic_repeats(bars, [note(0, 2*BAR, 60), note(2*BAR, 2*BAR, 60)],
                                             keys, bounds), ({}, []))
        # A held bar still has 240-tick eighths. A 480-tick displacement in a
        # double-length bar must not be accepted as a one-eighth pickup.
        held = [dict(b, start_tick=2*b["start_tick"], end_tick=2*b["end_tick"]) for b in bars]
        moved = [note(i*2*BAR + k*960 + (480 if i >= 2 else 0), 480, 60+pc)
                 for i in range(4) for k, pc in enumerate(((0, 4), (2, 7))[i % 2])]
        self.assertEqual(find_melodic_repeats(held, moved, [dict(keys[0], end_tick=8*BAR)], bounds),
                         ({}, []))
        bars[1]["meter"] = "2/2"
        self.assertEqual(find_melodic_repeats(bars, notes, keys, bounds), ({}, []))

    def test_unshared_phrases_converge_after_modulation_and_keep_clear_reharmonization(self):
        p = recurring_project()
        before = pass_one(p)
        after = plan_song_harmony_v2(p, enable_color=False)
        self.assertIn(before["version"], ("harmony_v2_pass1", "harmony_v2_round1"))
        links = after["melodic_repeat_links"]
        self.assertTrue(all(l["peer_start_measure"] - l["start_measure"] >= l["length"] for l in links))
        self.assertTrue({(1, 13, 2), (1, 13, 4)} <= {
            (l["start_measure"], l["peer_start_measure"], l["length"]) for l in links})
        self.assertEqual(labels(before, 2), [(0, "Dm")])
        self.assertNotEqual(labels(before, 14), [(0, "Em")])
        self.assertEqual(labels(after, 14), [(0, "Em")])
        self.assertEqual(labels(before, 18), [(0, "Gm")])
        self.assertEqual(labels(after, 18), [(0, "Gm")])
        self.assertGreater(after["measures"][13]["events"][0]["score_breakdown"]["coupling"], 0.)
        best_paths = [(e["play_measure"], e["at"], e["end_at"], e["root_pc"], e["quality"])
                      for phrase in after["phrase_candidates"] for e in phrase["paths"][0]["events"]]
        chosen = [(m["play_measure"], e["at"], e["end_at"], e["root_pc"], e["quality"])
                  for m in after["measures"] for e in m["events"]]
        self.assertEqual(best_paths, chosen)


class BassAndColorTests(unittest.TestCase):
    def test_stepwise_inversion_minor_walk_and_clean_final(self):
        # E -> B/D# -> C#m7 -> C#m7/B -> A -> E.
        p = fixture([observation(0, BAR, 4), observation(BAR, 2*BAR, 11, bass={3: 1.}),
                     observation(2*BAR, 2*BAR+960, 1, "m"),
                     observation(2*BAR+960, 3*BAR, 1, "m", bass={11: 1.}),
                     observation(3*BAR, 4*BAR, 9),
                     observation(4*BAR, 5*BAR, 4, bass={8: 1.},
                                 tones={0: .38, 4: .23, 7: .20, 11: .19})], 5, tonic=4)
        before = pass_one(p)
        self.assertEqual(labels(before, 3), [(0, "C#m")])
        after = plan_song_harmony_v2(p)
        self.assertEqual(after["version"], "harmony_v2_round2")
        self.assertEqual(labels(after, 2), [(0, "B/D#")])
        self.assertEqual(labels(after, 3), [(0, "C#m7"), (960, "C#m7/B")])
        self.assertEqual(labels(after, 5), [(0, "E")])
        for m, old_m in zip(after["measures"], before["measures"]):
            for e in m["events"]:
                original = next(o for o in old_m["events"] if o["at"] <= e["at"] < o["end_at"])
                self.assertEqual(e["root_pc"], original["root_pc"])
                self.assertIn(e["quality"], {"": {"", "7", "maj7", "add9", "sus2"},
                                              "m": {"m", "m7"}, "sus4": {"sus4"},
                                              "m7b5": {"m7b5"}}[original["quality"]])

    def test_soft_descending_minor_seventh_bass_keeps_vi_before_IV(self):
        p = fixture([observation(0, BAR, 0),
                     observation(BAR, BAR+960, 9, "m", bass={9: .41, 4: .33, 0: .26}),
                     observation(BAR+960, 2*BAR, 9, "m", bass={7: .43, 9: .31, 4: .26},
                                 tones={0: .27, 3: .32, 7: .22, 10: .19}),
                     observation(2*BAR, 3*BAR, 5), observation(3*BAR, 4*BAR, 0)], 4)
        plan = plan_song_harmony_v2(p)
        self.assertEqual(labels(plan, 2), [(0, "Am7"), (960, "Am7/G")])
        self.assertEqual(labels(plan, 3), [(0, "F")])

    def test_opening_downbeats_protect_song_vocal_and_key_entries(self):
        # Each tonic over its fifth is followed by the dominant, a context
        # that normally licenses a second inversion. Bar 7 is the control.
        roots = (0, 7, 0, 7, 2, 9, 2, 9, 2)
        windows = [observation(i*BAR, (i+1)*BAR, root,
                               bass={(root+7) % 12: 1.} if i in (0, 2, 4, 6) else None)
                   for i, root in enumerate(roots)]
        p = fixture(windows, len(roots))
        vocal = p["accepted_vocal_project"]
        vocal["quantized_notes"] = [note(2*BAR, BAR, 64)]
        vocal["notation"]["key_segments"] = [dict(start_tick=4*BAR, key=dict(tonic_pc=2, mode="major"))]
        plan = plan_song_harmony_v2(p)
        self.assertEqual([labels(plan, m) for m in (1, 3, 5, 7)],
                         [[(0, "C")], [(0, "C")], [(0, "D")], [(0, "D/A")]])

    def realize(self, rows, vocal=(), peers=None, tonics=()):
        measures, windows = [], []
        for i, (root, core, degree, chroma, bass) in enumerate(rows):
            a, b = i * BAR, (i+1) * BAR
            event = dict(at=0, end_at=BAR, root_pc=root, quality=core, degree=degree,
                         harmonic_tonic_pc=tonics[i] if tonics else 0, harmonic_mode="major")
            measures.append(dict(play_measure=i+1, start_tick=a, end_tick=b, meter="4/4", events=[event]))
            windows.append(observation(a, b, root, core, tones=chroma, bass=bass))
        evidence = acoustic_evidence(fixture(windows, len(windows)))
        refine_harmony_colors_and_bass(measures, evidence, vocal, len(rows), peers)
        return [m["events"][0]["sounding_name"] for m in measures]

    def test_chroma_and_vocal_limits_for_each_extension(self):
        last = (0, "", "I", None, None)
        cases = [
            ((2, "m", "ii", {0: .40, 3: .28, 7: .20, 10: .12}, None), [], "Dm7"),
            ((2, "m", "ii", {0: .45, 3: .28, 7: .20, 10: .07}, None), [], "Dm"),
            ((2, "m", "ii", {0: .45, 3: .28, 7: .20, 10: .07}, None), [note(0, BAR, 60)], "Dm7"),
            ((2, "m", "ii", {0: .40, 3: .28, 7: .20, 10: .12}, None), [note(0, BAR, 61)], "Dm"),
            ((7, "", "V", {0: .38, 4: .27, 7: .20, 10: .15}, None), [], "G7"),
            ((7, "", "V", {0: .38, 4: .17, 7: .20, 10: .15, 11: .10}, None), [], "G"),
            ((7, "", "V", {0: .38, 4: .27, 7: .20, 10: .15}, {11: 1.}), [], "G/B"),
            ((0, "", "I", {0: .41, 4: .21, 7: .22, 11: .16}, None), [], "C"),
            ((0, "", "I", {0: .39, 4: .21, 7: .22, 11: .18}, None), [], "Cmaj7"),
            ((0, "", "I", {0: .41, 4: .21, 7: .22, 11: .16}, None), [note(0, BAR, 60)], "C"),
            ((0, "", "I", {0: .40, 2: .17, 4: .21, 7: .22}, None), [], "Cadd9"),
            ((0, "", "I", {0: .45, 2: .22, 4: .03, 7: .30}, None), [], "Csus2"),
            ((0, "", "I", {0: .45, 2: .16, 4: .05, 7: .34}, None), [], "C"),
        ]
        for row, vocal, expected in cases:
            with self.subTest(expected=expected, row=row, vocal=vocal):
                self.assertEqual(self.realize([row, last], vocal), [expected, "C"])
        dominant = cases[4][0]
        self.assertEqual(self.realize([dominant, (9, "m", "vi", None, None)])[0], "G")

    def test_peer_color_smoothing_requires_compatible_peers_and_some_local_support(self):
        def minor(amount):
            return (2, "m", "ii", {0: .51-amount, 3: .24, 7: .25, 10: amount}, None)
        rows = [minor(.09), minor(.14), minor(.14), minor(.0), (0, "", "I", None, None)]
        self.assertEqual(self.realize(rows), ["Dm", "Dm7", "Dm7", "Dm", "C"])
        peers = {1: {2: 1., 3: 1.}, 4: {2: 1., 3: 1.}}
        self.assertEqual(self.realize(rows, peers=peers), ["Dm7", "Dm7", "Dm7", "Dm", "C"])
        rows[1:3] = [(9, "m", "vi", r[3], None) for r in rows[1:3]]
        self.assertEqual(self.realize(rows, peers=peers)[0], "Dm")

    def test_two_visits_share_one_color_in_either_order(self):
        tonic = (0, "", "I", None, None)
        def minor(amount):
            return (2, "m", "ii", {0:.50-amount, 3:.25, 7:.25, 10:amount}, None)
        for amounts, expected in (((.095,.14), "Dm7"), ((.08,.115), "Dm")):
            for first, second in (amounts, amounts[::-1]):
                self.assertEqual(self.realize([minor(first), minor(second), tonic],
                                              peers={2:{1:.79}}), [expected, expected, "C"])

    def test_different_bass_polarity_and_contradictory_sevenths_remain_local(self):
        tonic = (0, "", "I", None, None)
        strong = (7, "", "V", {0:.3, 4:.27, 7:.23, 10:.20}, None)
        inverted = (7, "", "V", {0:.35, 4:.25, 7:.3, 10:.10}, {11:1.})
        minor = (7, "m", "ii", {0:.35, 3:.25, 7:.3, 10:.10}, None)
        major_seventh = (7, "", "V", {0:.28, 4:.25, 7:.25, 11:.16, 10:.06}, None)
        for peer, expected in ((inverted,"G/B"), (minor,"Gm"), (major_seventh,"G")):
            self.assertEqual(self.realize([strong, peer, tonic], peers={1:{2:.9}}),
                             ["G7", expected, "C"])

    def test_modulation_and_sung_tonic_do_not_transfer_extensions(self):
        rows = [(2, "m", "ii", {0:.4, 3:.25, 7:.21, 10:.14}, None),
                (5, "m", "ii", {0:.46, 3:.25, 7:.20, 10:.09}, None),
                (0, "", "I", None, None)]
        self.assertEqual(self.realize(rows, peers={1:{2:1.}}, tonics=(0,3,0)), ["Dm7","Fm","C"])
        major = (0, "", "I", {0:.38, 4:.22, 7:.20, 11:.20}, None)
        self.assertEqual(self.realize([major,major,rows[-1]], [note(0,BAR,60)], peers={1:{2:1.}}),
                         ["C","Cmaj7","C"])


def unshared_bar_pairs(links, repeat_plan, project):
    """Exclude previously shared performance, progression and printed-repeat pairs."""
    pairs = {(link["start_measure"] + i, link["peer_start_measure"] + i)
             for link in links for i in range(link["length"])}
    shared = set()
    for block in (repeat_plan or {}).get("blocks", []):
        for left, right in combinations(block["occurrences"], 2):
            count = min(a["last"] - a["first"] + 1 for a in (left, right))
            for i in range(count):
                shared.add(tuple(sorted((left["first"]+i, right["first"]+i))))
    if not pairs:
        return pairs

    def audio_span(bar):
        meter = bar["meter"]
        if not isinstance(meter, str):
            meter = "/".join(map(str, meter))
        return (round(bar["start_seconds"], 3), round(bar["end_seconds"], 3), meter)

    arrangement_pairs = set()
    for group in project.get("guitar_performance_edition", {}).get("groups", []):
        for a, b in combinations(group["starts"], 2):
            for i in range(1, group["length"] + 1):  # group starts are zero-based
                arrangement_pairs.add(tuple(sorted((a+i, b+i))))
    reuse = project["arrangements"]["guitar"].get("readable_reuse", {})
    families = defaultdict(list)
    for phrase in reuse.get("phrases", []):
        if phrase.get("family_id"):
            families[phrase["family_id"]].append(phrase["measures"])
    for family in families.values():
        for left, right in combinations(family, 2):
            arrangement_pairs.update(tuple(sorted(pair)) for pair in zip(left, right))

    current = {bar["play_measure"]: audio_span(bar) for bar in resolve_bars(project, repeat_plan)}
    for old_bars, exclusions in (((repeat_plan or {}).get("actual_measure_timeline", []), shared),
                                 (measure_timeline(project), arrangement_pairs)):
        if exclusions:
            old = {audio_span(bar): int(bar["number"]) for bar in old_bars}
            aligned = {m: old.get(span) for m, span in current.items()}
            pairs = {(a, b) for a, b in pairs if aligned[a] is not None and aligned[b] is not None
                     and tuple(sorted((aligned[a], aligned[b]))) not in exclusions}
    return pairs


def bar_signature(bar):
    # Root and basic quality on the written eighths also compare different split rhythms.
    width = bar["end_tick"] - bar["start_tick"]
    result = []
    for at in range(0, width, 240):
        e = next(e for e in bar["events"] if e["at"] <= at < e["end_at"])
        core = {"7": "", "maj7": "", "sus2": "", "add9": "", "m7": "m"}.get(e["quality"], e["quality"])
        result.append(((e["root_pc"] - e["harmonic_tonic_pc"]) % 12, core))
    return result


@unittest.skipUnless(SONGS, "未配置本机回归曲库")
class RealLibraryTests(unittest.TestCase):
    def test_library_grids_endings_time_and_unshared_repeat_agreement(self):
        sources = library_sources()
        self.assertEqual(len(sources), 23)
        decode_time = load_time = 0.
        endings = []
        meters = set()
        checked_four_four = False
        before_agree = after_agree = cells = pairs_count = 0
        for title, path in sources.items():
            t = perf_counter()
            project, repeat = load_source(path)
            ready = perf_counter()
            plan = plan_song_harmony_v2(project, repeat_plan=repeat)
            decode_time += perf_counter() - ready
            load_time += ready - t
            with self.subTest(title=title):
                for bar in plan["measures"]:
                    meters.add(bar["meter"])
                    events = bar["events"]
                    if events:
                        cuts = tuple([e["at"] for e in events] + [events[-1]["end_at"]])
                        self.assertIn(cuts, legal_templates(bar))
                        self.assertTrue(all(e["end_at"] == n["at"] for e, n in zip(events, events[1:])))
                        if bar["meter"] == "4/4" and cuts[-1] == BAR and 480 in cuts:
                            self.assertEqual(cuts, (0, 480, 960, BAR))
                    for e in events:
                        tonic, mode = e["harmonic_tonic_pc"], e["harmonic_mode"]
                        expected = pitch_name(e["root_pc"], tonic, mode) + e["quality"]
                        if e["root_pc"] != e["bass_pc"]:
                            expected += "/" + pitch_name(e["bass_pc"], tonic, mode)
                        self.assertEqual(e["sounding_name"], expected)
                last = plan["boundaries"]["last_sounding_measure"]
                tail = plan["measures"][last-1]["events"][-1]
                self.assertEqual(tail["root_pc"], tail["bass_pc"])
                self.assertIn(tail["quality"], ("", "m"))
                song_meters = {m["meter"] for m in plan["measures"]}
                first_four_four = not checked_four_four and song_meters == {"4/4"}
                if first_four_four or song_meters & {"3/4", "6/8", "4/8"}:
                    self.assertEqual(tail["root_pc"], tail["harmonic_tonic_pc"])
                checked_four_four |= first_four_four
                if tail["root_pc"] != tail["harmonic_tonic_pc"]:
                    endings.append((title, tail["sounding_name"], tail["harmonic_tonic_pc"]))
                pairs = unshared_bar_pairs(plan["melodic_repeat_links"], repeat, project)
                if pairs:
                    baseline = plan_song_harmony_v2(project, repeat_plan=repeat, enable_coupling=False,
                                                     enable_color=False, top_k=0)
                    bars = {m for pair in pairs for m in pair}
                    before = {m: bar_signature(baseline["measures"][m-1]) for m in bars}
                    after = {m: bar_signature(plan["measures"][m-1]) for m in bars}
                    for left, right in pairs:
                        self.assertEqual(len(before[left]), len(before[right]))
                        cells += len(before[left])
                        before_agree += sum(a == b for a, b in zip(before[left], before[right]))
                        after_agree += sum(a == b for a, b in zip(after[left], after[right]))
                    pairs_count += len(pairs)
        print(f"\nRound 2 library: {len(sources)} songs; load {load_time:.3f}s; decode {decode_time:.3f}s "
              f"({decode_time / len(sources):.3f}s/song); clean tonic endings {len(sources)-len(endings)}; "
              f"{pairs_count} unshared pairs, agreement {before_agree}/{cells} -> {after_agree}/{cells}.",
              flush=True)
        self.assertTrue(checked_four_four)
        self.assertTrue({"3/4", "6/8", "4/8"} <= meters)
        self.assertGreater(cells, 0)
        self.assertGreater(after_agree, before_agree)
        self.assertLess(decode_time / len(sources), 1.5)
        self.assertLess(load_time + decode_time, 35.)


if __name__ == "__main__":
    unittest.main()
