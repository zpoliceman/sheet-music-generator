"""Regression fixtures for choosing the first guitar performance on paper."""

import copy
import unittest

from similar_accompaniment import guitar_features, related, similar_candidates


def fixture():
    bars = []
    notes = []
    chords = []
    grips = []
    letters = []
    voice = []
    for i in range(13):
        t = i * 1920
        bars.append(
            dict(
                start_tick=t,
                end_tick=t + 1920,
                start_seconds=i * 2.0,
                end_seconds=(i + 1) * 2.0,
                meter=[4, 4],
            )
        )
        pc = (0, 5, 7, 0, 9, 5)[i % 6]
        chords.append(
            dict(
                start_tick=t,
                end_tick=t + 1920,
                root_pc=pc,
                quality="",
                bass_pc=pc,
                key={"label": "C"},
            )
        )
        grips.append(
            dict(
                start_tick=t,
                end_tick=t + 1920,
                root_pc=pc,
                quality="",
                bass_pc=pc,
                capo=0,
            )
        )
        for j in range(8):
            string = ([6, 3, 2, 1] if i < 6 else [6, 1, 3, 2])[j % 4]
            notes.append(
                dict(
                    start_tick=t + j * 240,
                    end_tick=t + (j + 1) * 240,
                    string=string,
                    fret=0,
                    role="bass" if j % 4 == 0 else "harmony",
                )
            )
        letters.append(dict(line_index=i, text=str(i % 6)))
        for j in range(4):
            voice.append(
                dict(
                    role="main",
                    line_index=i,
                    start_tick=t + j * 480,
                    end_tick=t + (j + 1) * 480,
                    pitch_midi=60 + j,
                )
            )
    guitar = dict(
        configuration={}, notes=notes, readable_harmony=chords, fingering_diagrams=grips
    )
    return (
        dict(
            arrangements={"guitar": guitar},
            shared_analysis={},
            accepted_vocal_project={
                "lyrics": {"characters": letters},
                "quantized_notes": voice,
            },
        ),
        bars,
    )


class FirstPerformanceTests(unittest.TestCase):
    def test_changed_strings_and_double_stops_keep_the_complete_phrase(self):
        p, bars = fixture()
        ns = p["arrangements"]["guitar"]["notes"]
        ns.append(dict(ns[49], string=5))
        signature = [str(i) for i in range(len(bars))]
        choices = similar_candidates(p, bars, signature)
        self.assertIn(
            (1, 7, 6), [(c["first"], c["second"], c["length"]) for c in choices]
        )
        self.assertEqual(ns[-1]["string"], 5)

    def test_music_changes_are_distinguished_from_pluck_order(self):
        project, bars = fixture()
        for kind in (
            "melody",
            "change_beat",
            "key",
            "bass",
            "pulse",
            "stroke",
            "meter",
        ):
            with self.subTest(kind=kind):
                p = copy.deepcopy(project)
                b = copy.deepcopy(bars)
                g = p["arrangements"]["guitar"]
                i = 6
                t = b[i]["start_tick"]
                if kind == "melody":
                    g["notes"][48]["role"] = "instrumental_melody"
                elif kind == "change_beat":
                    g["readable_harmony"][i]["start_tick"] += 240
                elif kind == "key":
                    g["readable_harmony"][i]["key"]["label"] = "D"
                elif kind == "bass":
                    g["readable_harmony"][i]["bass_pc"] = 4
                elif kind == "pulse":
                    g["notes"] = [
                        n
                        for n in g["notes"]
                        if not (
                            t <= n["start_tick"] < t + 1920
                            and (n["start_tick"] - t) % 480
                        )
                    ]
                elif kind == "stroke":
                    g["attack_events"] = [
                        dict(start_tick=t, kind="strum", stroke="down")
                    ]
                elif kind == "meter":
                    b[i]["meter"] = [3, 4]
                f = guitar_features(p, b)
                self.assertFalse(related(f[0], f[i]))

    def test_three_bars_and_unrelated_vocals_stay_written_out(self):
        p, b = fixture()
        # Two visits to the same three-bar phrase with distinct strings.
        short = copy.deepcopy(p)
        for j, h in enumerate(short["arrangements"]["guitar"]["readable_harmony"][:6]):
            h.update(root_pc=(0, 5, 7)[j % 3], bass_pc=(0, 5, 7)[j % 3])
        for j, h in enumerate(
            short["arrangements"]["guitar"]["fingering_diagrams"][:6]
        ):
            h.update(root_pc=(0, 5, 7)[j % 3], bass_pc=(0, 5, 7)[j % 3])
        for c in short["accepted_vocal_project"]["lyrics"]["characters"]:
            c["text"] = str(c["line_index"] % 3)
        self.assertFalse(similar_candidates(short, b[:6]))
        for n in p["accepted_vocal_project"]["quantized_notes"]:
            if n["line_index"] >= 6:
                n["pitch_midi"] = 60
        for c in p["accepted_vocal_project"]["lyrics"]["characters"]:
            if c["line_index"] >= 6:
                c["text"] = "另"
        self.assertFalse(similar_candidates(p, b))


if __name__ == "__main__":
    unittest.main()
