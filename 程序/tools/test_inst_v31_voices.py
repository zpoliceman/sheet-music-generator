"""Tests for phrase selection, isolated measure rescue and replay."""
from copy import deepcopy
import unittest

from accompaniment_analysis import SongClock
from instrumental_arrangement_v2 import _read_bound_evidence, _voice_policy
from harmony_v2_guitar import _digest
from test_instrumental_v2 import fixture, span
from voice_decomposition_v3 import decompose_section_voices, _sparse_measure_rescue, _verified_attack


def event(t, pitch, *, family="piano", energy=.65, rise=.75, end=None, views=None, **extra):
    return dict(start=t, end=end if end is not None else t+.24, pitch=pitch, family=family,
                views=views if views is not None else {"other_mid", "other_soft_l", "other_soft_r"},
                rel_e=energy, rise_dom=rise, pan=0., e_l=.02, e_r=.02, oct_below_ratio=.1,
                acoustic_source="other", **extra)


class Spectrum:
    valid = True
    has_stereo = False

    def __init__(self, sustained=False):
        self.sustained = sustained

    def holds_pitch(self, seconds, pitch, initial_energy):
        return self.sustained and pitch == 64 and initial_energy > 0


def voices(rows, spec=None):
    return decompose_section_voices(rows, spec or Spectrum(), [], None, [], allow_basic_pitch=False)


class VoiceTrackingTests(unittest.TestCase):
    def test_low_chord_goes_to_inner_only_while_previous_pitch_is_sounding(self):
        rows = [event(.2, 64, end=1.), event(.5, 47), event(.51, 52),
                event(.50, 40, family="bass"), event(.8, 65)]
        sustained = voices(rows, Spectrum(True))
        expired = voices(rows, Spectrum(False))
        self.assertEqual([n["pitch"] for n in sustained["lead_voice"]], [64, 65])
        self.assertEqual({n["pitch"] for n in sustained["inner_voices"]}, {47, 52})
        self.assertEqual([n["pitch"] for n in sustained["bass_voice"]], [40])
        self.assertEqual([n["pitch"] for n in expired["lead_voice"]], [64, 52, 65])

    def test_consensus_over_accompaniment_only_keeps_strong_one_sided_solo(self):
        rows = [event(.20, 66), event(.21, 78, views={"acc_mid"}, energy=1.),
                event(.60, 72, views={"other_soft_r"}, energy=1.)]
        actual = voices(rows)
        self.assertEqual([n["pitch"] for n in actual["lead_voice"]], [66, 72])
        self.assertEqual([n["pitch"] for n in actual["inner_voices"]], [78])

    def test_exposed_step_selects_internal_line_and_preserves_moving_high_voice(self):
        def phrase(tops):
            rows = [event(.52, 64, energy=.9)]
            for t, top, inner in zip((.20, .84, 1.16, 1.48, 1.80), tops, (63, 64, 64, 63, 64)):
                rows.extend((event(t, top, energy=.8), event(t, inner, energy=.62)))
            return [n["pitch"] for n in voices(rows)["lead_voice"]]

        self.assertEqual(phrase([71]*5), [63, 64, 64, 64, 63, 64])
        self.assertEqual(phrase([87, 87, 87, 85, 89]), [87, 64, 87, 87, 85, 89])

    def test_sparse_measure_uses_written_slot_and_never_recovers_rest_or_drum(self):
        vocal = fixture(count=3)["accepted_vocal_project"]
        clock = SongClock(vocal)
        bars = vocal["timing"]["measure_timeline"]
        section = dict(section_id="intro1", start_tick=0, end_tick=5760)
        allowed = [span(0, 5760)]
        rests = [span(2760, 2880)]
        gate = dict(allowed_onset_intervals=allowed, ringout_intervals=[], rest_intervals=rests)
        lead = [event(clock.seconds(t), p, verified_attack=True) for t, p in
                [(0, 64), (480, 64), (720, 63), (960, 64), (1440, 64), (3840, 64), (4320, 64), (4800, 64)]]
        pad = event(clock.seconds(1920)-.01, 64, family="organ")
        competing = event(clock.seconds(1920)+.01, 66, family="strings_ensemble")
        side = event(clock.seconds(2400), 64, views={"other_soft_l"}, rise=.27,
                     rescue_reason="near_threshold_side")
        at_rest = event(clock.seconds(2800), 63, family="organ")
        drums = event(clock.seconds(3360), 64, family="organ", drum_band_share=.85,
                      percussive_artifact=True)
        recovered, measures = _sparse_measure_rescue(lead, [pad, competing, at_rest, drums],
                                                     [side], bars, clock, gate, section)
        self.assertEqual([n["start"] for n in recovered], [pad["start"], side["start"]])
        self.assertTrue(all(_verified_attack(n, Spectrum(), {}) for n in recovered))
        self.assertIn(dict(start_tick=1920, regular_attacks=0, rescued_attacks=2), measures)

    def test_offline_evidence_records_the_actual_policy_and_binds_drums(self):
        gate = {"source_bindings": {"drums": {"path": "drums.wav", "sha256": "abc", "offset_seconds": -.06}}}
        melody = {"notes": []}
        legacy = dict(input_binding_digest="source", gate=gate, melody=melody,
                      digest=_digest(["source", gate, melody]))
        self.assertEqual(_read_bound_evidence(legacy, "source"), (gate, melody, {}))
        policy = _voice_policy(gate)
        current = dict(legacy, **policy, digest=_digest(["source", gate, melody, policy]))
        self.assertEqual(_read_bound_evidence(current, "source"), (gate, melody, policy))
        self.assertEqual(policy, dict(voice_policy_version="3.1", drums_available=True,
                                      drums=dict(sha256="abc", offset_seconds=-.06)))
        tampered = deepcopy(current)
        tampered["drums"]["offset_seconds"] = .06
        with self.assertRaisesRegex(ValueError, "鼓轨绑定"):
            _read_bound_evidence(tampered, "source")


if __name__ == "__main__":
    unittest.main()
