"""从原始分块复现跨缝中点抖动，无需模型、显卡或音频文件。"""
from copy import deepcopy
from itertools import pairwise
import unittest

from rosvot_smoke import stitch_segments


def blocks(left, right, seam=90.):
    result = []
    for index, rows, start in ((2, left, seam - 30), (3, right, seam)):
        notes, words = [], []
        for i, (a, b, pitch) in enumerate(rows):
            timing = dict(segment=index, local_index=i, start_seconds=a, end_seconds=b)
            notes.append(dict(timing, pitch_midi=pitch, is_rest=pitch == 0))
            words.append(dict(timing, text=None))
        result.append(dict(index=index, core_start_seconds=start, core_end_seconds=start + 30,
                           raw_notes=notes, raw_word_segments=words))
    return result


class SeamTests(unittest.TestCase):
    fields = ('raw_notes', 'raw_word_segments')

    def check_stitch(self, segments, field):
        original = deepcopy(segments)
        events = stitch_segments(segments, field)
        self.assertEqual(segments, original)
        self.assertTrue(all(e['end_seconds'] > e['start_seconds'] for e in events))
        self.assertTrue(all(a['end_seconds'] <= b['start_seconds'] for a, b in pairwise(events)))
        self.assertEqual(stitch_segments(segments, field), events)
        return events

    def test_outward_midpoints_recover_once_without_changing_neighbors(self):
        left, right = (89.701, 90.304, 65), (89.696, 90.299, 65)
        data = blocks([(89., left[0], 61), left], [right, (right[1], 91., 67)])
        for field in self.fields:
            with self.subTest(field=field):
                old = stitch_segments(data, field, version=1)
                self.assertEqual(len(old), 2)
                before, recovered, after = self.check_stitch(data, field)
                self.assertEqual([before, after], old)
                self.assertEqual((recovered['start_seconds'], recovered['end_seconds']), (89.701, 90.299))
                if field == 'raw_notes':
                    self.assertEqual(recovered['pitch_midi'], 65)
                    self.assertFalse(recovered['is_rest'])

    def test_reverse_jitter_retains_only_one_observed_attack(self):
        left, right = (89.696, 90.299, 65), (89.701, 90.304, 65)
        data = blocks([(89., left[0], 61), left], [right, (right[1], 91., 67)])
        for field in self.fields:
            with self.subTest(field=field):
                old = stitch_segments(data, field, version=1)
                self.assertEqual(len(old), 4)
                before, unique, after = self.check_stitch(data, field)
                self.assertIn(unique, old[1:3])
                self.assertEqual([before, after], [old[0], old[-1]])

    def test_exact_midpoint_owned_by_right_and_unrelated_events_unchanged(self):
        rows = [(14., 14.75, 61), (14.75, 15.25, 62), (15.25, 15.5, 0)]
        data = blocks(rows, rows, seam=15.)
        for field in self.fields:
            events = self.check_stitch(data, field)
            self.assertEqual(events, stitch_segments(data, field, version=1))
            self.assertEqual([e['segment'] for e in events], [2, 3, 3])
            events[0]['end_seconds'] = -1
            self.assertEqual(data[0][field][0]['end_seconds'], 14.75)

    def test_different_pitches_are_two_attacks(self):
        data = blocks([(89.7, 90.2, 60)], [(89.8, 90.3, 62)])
        notes = self.check_stitch(data, 'raw_notes')
        self.assertEqual([(n['pitch_midi'], n['start_seconds'], n['end_seconds']) for n in notes],
                         [(60, 89.7, 90.), (62, 90., 90.3)])

    def test_one_crossing_clips_only_its_overlapping_edge(self):
        for left, right, intervals in (
            ((89., 89.9, 61), (89.8, 90.6, 62), [(89., 89.9), (89.9, 90.6)]),
            ((89., 90.2, 61), (90.1, 90.6, 62), [(89., 90.1), (90.1, 90.6)]),
        ):
            for field in self.fields:
                events = self.check_stitch(blocks([left], [right]), field)
                self.assertEqual([(e['start_seconds'], e['end_seconds']) for e in events], intervals)

    def test_recovery_prefers_observed_pitch_over_rest(self):
        data = blocks([(89.71, 90.31, 0)], [(89.69, 90.29, 64)])
        event, = self.check_stitch(data, 'raw_notes')
        self.assertEqual(event, data[1]['raw_notes'][0])

    def test_never_fills_a_gap_from_only_one_window_or_incompatible_predictions(self):
        for right in ([], [(89.1, 89.9, 63)], [(89.4, 90.01, 63)], [(89.7, 90.29, 67)]):
            data = blocks([(89.71, 90.31, 63)], right)
            self.assertEqual(self.check_stitch(data, 'raw_notes'), [])

    def test_several_seams_and_short_last_core(self):
        data = blocks([(89.70, 90.31, 64)], [(89.69, 90.30, 64), (119.69, 120.30, 67)])
        tail = blocks([], [(119.70, 120.31, 67)], seam=120.)[1]
        tail['core_end_seconds'] = 120.5
        data.append(tail)
        for field in self.fields:
            events = self.check_stitch(data, field)
            self.assertEqual(len(events), 2)
            for event, seam in zip(events, (90., 120.)):
                self.assertLess(event['start_seconds'], seam)
                self.assertGreater(event['end_seconds'], seam)


if __name__ == '__main__':
    unittest.main()
