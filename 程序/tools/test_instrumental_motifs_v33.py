"""Policy 3.3 exercises with transposed motifs, independent competing lines and real spectra."""
from copy import deepcopy
import gzip
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
from instrumental_melody_v2 import extract_melody
from polyphonic_ir_v3 import StereoAnalyzer, VIEWS, build_clean_events, cache_key, cache_policy
from test_instrumental_v2 import fixture, span
from voice_decomposition_v3 import (decompose_section_voices, detect_instrumental_motifs,
                                    _reject_spikes, _sustain, _verified_attack)


def note(beat, pitch, family="strings_ensemble", **changes):
    return dict(dict(start=beat / 2, end=beat / 2 + .20, pitch=pitch, program=48, family=family,
                     views=set(VIEWS), acoustic_source="other", percussive_artifact=False,
                     rise_dom=.85, rise_l=.81, rise_r=.84, rel_e=.85, oct_below_ratio=.2,
                     e_l=.03, e_r=.035, pan=0., harmonicity=.4, drum_band_share=.02, ymt3_supported=True),
                **changes)


def line(pitches, family="strings_ensemble", start=0):
    return [note(start+i, pitch, family) for i,pitch in enumerate(pitches)]


def context(count=4, meter=(4, 4)):
    clock = SongClock(fixture(count=count, meter=meter)["accepted_vocal_project"])
    bars = clock.project["timing"]["measure_timeline"]
    section = dict(span(0, bars[-1]["end_tick"]), kind="intro")
    return clock, bars, section


def separate(events, version="3.3", **kwargs):
    clock, bars, section = context()
    spec = SimpleNamespace(valid=True, has_stereo=False, voice_policy_version=version)
    return decompose_section_voices(events, spec, bars, clock, [section], allow_basic_pitch=False,
                                    section=section, **kwargs)


def tones(result):
    return [(n["start"], n["pitch"]) for n in result["lead_voice"]]


class Motifs(unittest.TestCase):
    def test_local_string_opening_then_unchanged_guitar(self):
        strings = line([49, 73, 50, 74, 49, 73, 49, 73])
        guitar = line([69, 72, 67, 71, 66, 62, 65, 70], "guitar", start=8)
        noise = [note(b, 61, "guitar", views={"other_mid"}, rel_e=.12) for b in (0, 2.5, 4, 6)]
        rows = strings + guitar + noise
        original = deepcopy(rows)
        result = separate(rows)
        self.assertEqual(rows, original)
        self.assertEqual(tones(result), [(n["start"], n["pitch"]) for n in strings + guitar])
        phrase, = result["motif_voices"]
        self.assertEqual((phrase["period_beats"], phrase["cycle_count"]), (2, 4))
        self.assertEqual(phrase["register_tiers"], ["low", "high"])
        self.assertNotEqual(phrase["phrase_id"], phrase["motif_id"])
        self.assertTrue(all(n["phrase_id"] == phrase["phrase_id"] for n in phrase["events"]))
        self.assertTrue(all(n["rescue_verified"] for n in result["lead_voice"][:8]))
        self.assertTrue(all("motif_id" not in n for n in result["lead_voice"][8:]))
        self.assertEqual([w["dominant_family"] for w in result["stream_meta"]["foreground_windows"]],
                         ["strings_ensemble", "guitar"])

    def test_chord_pads_holds_and_repeated_sweeps_are_not_solos(self):
        for family in ("strings_ensemble", "organ", "synth_pad", "guitar"):
            for rows in ([note(i, p, family) for i in range(12) for p in (50, 57, 62)],
                         [note(i, p, family, end=(i+4)/2) for i,p in enumerate([52, 74]*6)],
                         [note(i, p, family, rise_dom=.08) for i,p in enumerate([52, 74]*6)],
                         [note(i, 67, family) for i in range(12)]):
                with self.subTest(family=family):
                    result = separate(rows)
                    self.assertEqual(result["motif_voices"], [])
                    if family != "guitar":
                        self.assertFalse(result["lead_voice"])

    def test_free_lead_keeps_attacks_while_figure_stays_in_inner_voice(self):
        free = line([62, 64, 71, 73, 70, 65, 62, 68], "wind_brass")
        backing = line([53, 77]*4)
        result = separate(free + backing)
        self.assertEqual(tones(result), [(n["start"],n["pitch"]) for n in free])
        phrase, = result["motif_voices"]
        self.assertTrue(all(not n["foreground"] for n in phrase["events"]))
        self.assertEqual(len([n for n in result["inner_voices"] if n.get("motif_id")]), len(backing))

    def test_artifacts_unconfirmed_views_and_other_stems(self):
        for changes in (dict(percussive_artifact=True), dict(drum_band_share=.45),
                        dict(acoustic_source="accompaniment"), dict(views={"acc_mid"}),
                        dict(views={"other_soft_l"}, rel_e=.1), dict(views={"other_mid"})):
            result = separate([dict(n, **changes) for n in line([51, 72]*5)])
            self.assertFalse(result["motif_voices"])
            self.assertFalse(result["lead_voice"])

    def test_mid_window_solo_does_not_erase_the_first_cycles(self):
        backing = line([50, 75]*4)
        solo = line([61, 62, 67, 69], "guitar", start=4)
        result = separate(backing + solo)
        self.assertEqual(tones(result), [(n["start"],n["pitch"]) for n in backing[:4]+solo])
        phrase, = result["motif_voices"]
        self.assertEqual([n["foreground"] for n in phrase["events"]], [True]*4+[False]*4)
        self.assertEqual({n["event_id"] for n in phrase["events"]},
                         {n["event_id"] for k in ("lead_voice","inner_voices") for n in result[k] if n.get("motif_id")})

    def test_unrelated_or_nonconsecutive_half_attacks_cannot_define_a_loop(self):
        clock, bars, section = context()
        rows = line([60]*8) + [note(b+.5, 67) for b in (0, 1, 3, 4)]
        self.assertFalse(detect_instrumental_motifs(rows,bars,clock,section=section))

    def test_meter_change_real_tempo_and_anticipated_attacks(self):
        clock,bars,section = context()
        lengths = (4, 2, 3, 4)
        beat = 0
        for b, count in zip(bars,lengths):
            b.update(start_tick=beat*480,end_tick=(beat+count)*480,meter=[count,4])
            beat += count
        clock.project["timing"]["knots"] = [dict(quarter=i,seconds=i*.43+i*i*.012) for i in range(beat+1)]
        clock = SongClock(clock.project)
        section.update(end_tick=beat*480,end_seconds=clock.seconds(beat*480))
        rows = line([51, 68]*6)
        for i,n in enumerate(rows):
            n.update(start=clock.seconds(480*i)-(.03 if i else 0), end=clock.seconds(480*i+180))
        phrase, = detect_instrumental_motifs(rows, bars, clock, section=section)
        self.assertEqual(phrase["cycle_count"],6)
        self.assertEqual([n["start_seconds"] for n in phrase["events"]], [n["start"] for n in rows])

    def test_same_instrument_chord_fragments_cannot_create_a_half_beat_solo(self):
        rows = line([60]*8,"guitar")
        for i in range(8):
            rows.extend([note(i+.5,67,"guitar"),note(i+.25,64,"guitar"),note(i+.75,72,"guitar")])
        self.assertFalse(separate(rows)["motif_voices"])

    def test_periods_and_actual_short_bars(self):
        for period, pattern in ((1, [60]), (2, [60, 71]), (3, [60, 62, 67]), (4, [60, 67, 62, 70])):
            with self.subTest(period=period):
                clock,bars,section = context(meter=(max(2,period),4))
                rows = line(pattern * 3, "piano")
                if period == 1:
                    rows.extend(note(i+.5, 65, "piano") for i in range(3))
                phrase, = detect_instrumental_motifs(rows, bars, clock, section=section)
                self.assertEqual((phrase["period_beats"], phrase["cycle_count"]), (period, 3))
                self.assertEqual(len(phrase["events"]), max(2,period)*3)

    def test_unmetered_gaps_rests_vocals_and_pure_strum_split_runs(self):
        clock,bars,section = context()
        rows = line([53, 79]*4)
        for options in (dict(section=dict(section,kind="vocal")),
                        dict(section=section, pure_strum=True),
                        dict(section=section,zones=[span(0,1800),span(1920,3840)])):
            self.assertFalse(detect_instrumental_motifs(rows, bars, clock, **options))

    def test_verified_attack_survives_large_leaps_and_drum_rejection(self):
        result = separate(line([53, 77]*4))
        lead = [dict(n, views={"other_mid"}, end=n["start"]+.12) for n in result["lead_voice"]]
        spec = SimpleNamespace(valid=True, bandL=None)
        self.assertEqual(_reject_spikes(lead, [], [span(0,3840)]), lead)
        self.assertEqual(_sustain(dict(lead[0],end=1.),lead[1:2],spec), 0.)
        self.assertTrue(_verified_attack(lead[0],spec,{}))
        self.assertFalse(_verified_attack(dict(lead[0],drum_band_share=.65),spec,{}))

    def test_moving_string_solo_without_period(self):
        rows = line([51, 60, 65, 63, 67, 70, 58])
        result = separate(rows)
        self.assertFalse(result["motif_voices"])
        self.assertEqual(tones(result), [(n["start"],n["pitch"]) for n in rows])
        self.assertTrue(result["stream_meta"]["foreground_windows"][0]["string_foreground"])

    def test_legacy_paths_and_clean_event_metrics(self):
        events = line([49, 73]*4)
        for version in ("3.1", "3.2"):
            result = separate(events,version)
            self.assertNotIn("motif_voices", result)
            self.assertNotIn("foreground_windows", result["stream_meta"])
            self.assertEqual(result["inner_voices"],events)
        row = note(1,61, end=.61, rise_dom=.4)
        spec = SimpleNamespace(measure_note=lambda t,p: row)
        raw = [dict(row, view=v) for v in VIEWS]
        for version in ("3.1", "3.2"):
            self.assertFalse(build_clean_events(raw,spec,voice_policy_version=version))
        kept, = build_clean_events(raw,spec,voice_policy_version="3.3")
        for k in ("start","end","pitch","family","program","views","rise_dom","rel_e",
                  "oct_below_ratio","drum_band_share","acoustic_source"):
            self.assertEqual(kept[k],row[k])

    def test_new_short_string_candidate_cannot_veto_an_upper_free_voice(self):
        low = note(1, 55, end=.61, rise_dom=.4)
        high = note(1, 67, "piano", rel_e=.22, oct_below_ratio=2., views={"other_mid"})
        raw = [dict(r,view=v) for r in (low,high) for v in r["views"]]
        spec = SimpleNamespace(measure_note=lambda t,p:low if p==low["pitch"] else high)
        rows = build_clean_events(raw,spec,voice_policy_version="3.3")
        self.assertEqual([r["pitch"] for r in rows],[55,67])
        self.assertTrue(rows[0]["retained_for_motif"])
        self.assertEqual(tones(separate(rows)),[(high["start"],high["pitch"])])


class SpectralVerification(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.rate = 44100
        self.audio = np.zeros((self.rate * 5, 2))
        self.path = self.folder / "stereo.wav"

    def play(self, row):
        start = round(row["start"] * self.rate)
        samples = np.arange(round((row["end"] - row["start"]) * self.rate))
        freq = 440 * 2 ** ((row["pitch"] - 69) / 12)
        wave = .15 * np.sin(2*np.pi*freq*samples/self.rate)
        self.audio[start:start+len(wave)] += wave[:,None]

    def test_missing_turn_needs_resolved_frequency_and_growth(self):
        rows = line([57, 76]*4)
        rows.extend(note(i+.5,62) for i in (0,2))
        clock,bars,section = context()
        candidates = [note(i+.5,62) for i in (4,6)]
        for offset,expected in ((None,2),(1,2),(0,3)):
            self.audio.fill(0)
            if offset is not None:
                self.play(note(4.5,62+offset))
            sf.write(self.path,self.audio,self.rate)
            spec = StereoAnalyzer(self.path,0,0,5)
            motif, = detect_instrumental_motifs(rows,bars,clock,section=section,spec=spec,
                                                rescue_pool=candidates[:1],inner_voices=candidates[1:])
            turns = [e for e in motif["events"] if e["motif_role"] == "intra_beat_turn"]
            self.assertEqual(len(turns),expected)
            if expected==3:
                self.assertEqual(turns[-1]["verification"],"remeasured_turn")
                self.assertGreater(turns[-1]["spectral_rise"],.9)
        self.audio.fill(0)
        self.play(note(4,62,end=2.7))
        sf.write(self.path,self.audio,self.rate)
        spec = StereoAnalyzer(self.path,0,0,5)
        self.assertIsNone(spec.verify_motif_turn(2.25,62,2.5))

    def test_real_extraction_uses_one_id_per_event_and_preserves_old_schema(self):
        rows = line([54, 78]*4)
        turns = [note(i+.5,59) for i in (0,2,4)]
        for n in rows + turns:
            self.play(n)
        sf.write(self.path,self.audio,self.rate)
        policy = cache_policy("stem","acc")
        key = cache_key(policy)
        tracks = {v:[dict(start=r["start"],end=r["end"],pitch=r["pitch"],program=r["program"],
                          family=r["family"], view=v) for r in rows+turns[:2]] for v in VIEWS}
        payload = dict(schema_version=1,key=key,binding=policy,tracks=tracks,
                       sample_rate=self.rate,duration_seconds=5.,channels=2)
        (self.folder / f"ymt3_v1_{key}.json.gz").write_bytes(gzip.compress(json.dumps(payload).encode()))
        p = fixture(count=2)
        p["shared_analysis"]["sections"][0]["id"] = "intro1"
        sources = dict(other=dict(path=str(self.path),sha256="stem"),accompaniment=dict(sha256="acc"))
        gate = dict(source_bindings=sources, allowed_onset_intervals=[span(0,3840)],
                    ringout_intervals=[],rest_intervals=[])
        def extract(**kwargs):
            return extract_melody(p["shared_analysis"], p["accepted_vocal_project"], p["arrangements"]["guitar"],
                                  gate,cache_dir=self.folder,ymt3_policy="required",**kwargs)
        self.assertEqual(extract(),extract(voice_policy_version="3.2"))
        for version in ("3.1","3.2"):
            old = extract(voice_policy_version=version)
            self.assertNotIn("motif_voices",old["polyphonic_ir"])
            self.assertFalse(any("phrase_id" in n for n in old["notes"]))
        result = extract(voice_policy_version="3.3")
        ir = result["polyphonic_ir"]
        phrase, = ir["motif_voices"]
        self.assertEqual(len(phrase["events"]),len(rows)+len(turns))
        ids = {n["event_id"] for n in phrase["events"]}
        self.assertEqual(ids,{n["event_id"] for n in ir["lead_voice"]})
        self.assertEqual(ids,{n["polyphonic_event_id"] for n in result["notes"]})
        for n in result["notes"]:
            self.assertEqual(n["recovered_by"],"repeating_instrumental_motif")
            self.assertTrue(n["verified_attack"] and n["rescue_verified"])
            self.assertEqual(n["phrase_id"],phrase["phrase_id"])
            self.assertEqual(n["motif_id"],phrase["motif_id"])
            self.assertIn(n["motif_role"],("primary_attack","intra_beat_turn"))
            self.assertIn(n["register_tier"],("low","high"))
        self.assertEqual(sum(n["verification"]=="spectral_turn" for n in phrase["events"]),1)
        json.dumps(result,allow_nan=False)

