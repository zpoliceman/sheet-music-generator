"""Program classification, narrow-band evidence and isolated rescue candidates."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import numpy as np
import soundfile as sf

from polyphonic_ir_v3 import (MELODIC_FAMILIES, PAD_FAMILIES, VIEWS, PolyphonicNoteEvent,
                              StereoAnalyzer, build_clean_events, is_percussive_artifact,
                              song_observations)
from polyphonic_transcribe_v3 import _family


def note(view, start=.4, end=.62, *, pitch=69, program=0, family="piano"):
    return dict(view=view, start=start, end=end, pitch=pitch, program=program, family=family)


class Measured:
    def __init__(self, *, pan=-.35, rise=.27, drum_share=None):
        self.pan, self.rise, self.drum_share = pan, rise, drum_share

    def measure_note(self, seconds, pitch):
        return dict(pan=self.pan, e_l=.02, e_r=.01, rise_dom=self.rise, rise_l=self.rise,
                    rise_r=self.rise, rel_e=.7, oct_below_ratio=.07)

    def note_diagnostics(self, seconds, pitch, end):
        return dict(acoustic_source="other", drum_band_share=self.drum_share, harmonicity=.65)


class ProgramAndRescueTests(unittest.TestCase):
    def test_programs_remap_before_evidence_votes_without_mutating_cache(self):
        expected = {**dict.fromkeys(range(104, 112), "other"),
                    **dict.fromkeys(range(112, 120), "unpitched_percussion"),
                    **dict.fromkeys(range(120, 128), "sound_effects")}
        self.assertEqual({program: _family(program) for program in expected}, expected)
        tracks = {view: [] for view in VIEWS}
        tracks["other_mid"] = [note("other_mid", .4 + i*.2, .5 + i*.2, program=program, family="other")
                               for i, program in enumerate(expected)]
        translated = list(song_observations({"tracks": tracks}, {"other": {}, "accompaniment": {}}))
        self.assertEqual([row["family"] for row in translated], list(expected.values()))
        self.assertTrue(all(row["family"] == "other" for row in tracks["other_mid"]))
        self.assertTrue({"unpitched_percussion", "sound_effects"}.isdisjoint(MELODIC_FAMILIES | PAD_FAMILIES))

        mixed = [note("other_mid"), note("acc_mid", program=119, family="other")]
        event = build_clean_events(mixed, Measured())[0]
        self.assertEqual((event["family"], event["views"]), ("piano", {"other_mid"}))
        unpitched = [note("acc_mid", program=117, family="other")]
        self.assertEqual(build_clean_events(unpitched, Measured())[0]["family"], "unpitched_percussion")

    def test_pool_keeps_short_pads_and_consistent_near_threshold_side_out_of_clean_events(self):
        rows = [note("other_mid", end=.51, program=16, family="organ"),
                note("other_soft_l", .70, .96, pitch=71),
                note("other_soft_r", 1.00, 1.26, pitch=71),
                note("other_mid", 1.50, 1.74, program=16, family="organ")]
        regular, rescue = build_clean_events(rows, Measured(), return_rescue_pool=True)
        self.assertEqual([(n["start"], n["family"]) for n in regular], [(1.5, "organ")])
        self.assertEqual([(n["start"], n["rescue_reason"]) for n in rescue],
                         [(.4, "short_pad_attack"), (.7, "near_threshold_side")])
        for row in rescue:
            result = PolyphonicNoteEvent.from_observation("note", {**row, "rescue_verified": True}).to_dict()
            self.assertEqual(result["rescue_reason"], row["rescue_reason"])
            self.assertEqual(result["harmonicity"], .65)
            self.assertTrue(result["rescue_verified"])
            self.assertEqual(result["acoustic_source"], "other")


class NarrowBandTests(unittest.TestCase):
    def write_tones(self, path, rate, offset, tones):
        t = offset + np.arange(rate) / rate
        samples = np.zeros(len(t))
        for frequency, amplitude, start, end in tones:
            samples += amplitude * np.sin(2 * np.pi * frequency * t) * ((t >= start) & (t < end))
        sf.write(path, samples, rate, subtype="FLOAT")

    def test_power_uses_shared_time_and_frequency_grid_and_fallback_does_not_include_drums(self):
        with TemporaryDirectory() as tmp:
            other, drums = Path(tmp) / "other.wav", Path(tmp) / "drums.wav"
            self.write_tones(other, 16000, .10, [(440, .08, .42, .80), (880, .04, .42, .80)])
            self.write_tones(drums, 22050, .20317, [(440, .16, .42, .80), (880, .08, .42, .80),
                                                    (2143, .30, .42, .80)])
            binding = {"path": str(drums), "offset_seconds": .20317}
            spec = StereoAnalyzer(other, .10, 0., 1., drums=binding)
            fields = spec.measure_note(.42, 69, end=.68)
            self.assertAlmostEqual(fields["drum_band_share"], .80, delta=.02)
            self.assertGreater(fields["harmonicity"], .9)
            self.assertTrue(spec.holds_pitch(.6, 69, max(fields["e_l"], fields["e_r"])))
            self.assertFalse(spec.holds_pitch(.97, 69, max(fields["e_l"], fields["e_r"])))
            self.assertIsNone(spec.note_diagnostics(.42, 69, .445)["harmonicity"])
            self.assertIsNone(spec.note_diagnostics(.15, 69, .32)["drum_band_share"])
            self.assertIsNone(spec.note_diagnostics(.97, 69, 1.08)["drum_band_share"])
            alternate = StereoAnalyzer(other, .10, 0., 1., acoustic_source="accompaniment", drums=binding)
            fallback = alternate.note_diagnostics(.42, 69, .68)
            self.assertEqual(fallback["acoustic_source"], "accompaniment")
            self.assertIsNone(fallback["drum_band_share"])
            self.assertFalse(alternate.holds_pitch(.6, 69, fields["e_l"]))
            missing = StereoAnalyzer(other, .10, 0., 1., drums={"path": str(drums.with_suffix(".missing"))})
            self.assertIsNone(missing.note_diagnostics(.42, 69, .68)["drum_band_share"])
            invalid = StereoAnalyzer(other, .10, 0., 1., drums={**binding, "sha256": "0" * 64})
            with self.assertRaisesRegex(ValueError, "SHA-256.*drums"):
                invalid.note_diagnostics(.42, 69, .68)

    def test_drum_only_acc_mid_is_flagged_but_strong_drum_under_real_melody_survives(self):
        with TemporaryDirectory() as tmp:
            other, drums = Path(tmp) / "other.wav", Path(tmp) / "drums.wav"
            self.write_tones(other, 16000, 0., [(311, .10, .24, .45), (440, .07, .63, .90),
                                                (880, .04, .63, .90)])
            self.write_tones(drums, 16000, 0., [(440, .32, .24, .45), (440, .32, .63, .90)])
            spec = StereoAnalyzer(other, 0., 0., 1., drums={"path": str(drums)})
            for family, program in (("piano", 0), ("guitar", 25)):
                with self.subTest(family=family):
                    rows = [note("acc_mid", .24, .44)]
                    rows.extend(note(view, .63, .89, family=family, program=program)
                                for view in ("other_mid", "other_soft_l", "acc_mid"))
                    artifacts = build_clean_events(rows, spec)
                    self.assertEqual([n["percussive_artifact"] for n in artifacts], [True, False])
                    self.assertGreater(artifacts[1]["drum_band_share"], .78)
                    extreme = {**artifacts[1], "harmonicity": .09, "rise_dom": .19}
                    self.assertTrue(is_percussive_artifact(extreme))
                    self.assertFalse(is_percussive_artifact({**extreme, "harmonicity": None}))
                    serialized = PolyphonicNoteEvent.from_observation("drum_artifact", artifacts[0]).to_dict()
                    self.assertTrue(serialized["percussive_artifact"])
                    self.assertEqual(serialized["drum_band_share"], artifacts[0]["drum_band_share"])
                    self.assertEqual(serialized["acoustic_source"], "other")


if __name__ == "__main__":
    unittest.main()
