"""同音拆分的三级边界、旧版输出和多语种证据回归。"""
import hashlib
import json
import math
import unittest
from unittest.mock import patch

import word_note_alignment as alignment
from english_lyrics import align_multilingual_notes
from musical_decode import soft_lyrics


def note(start=0., end=.5, name='hold'):
    return dict(id=name, source_note_id=name, pitch_midi=62, start_seconds=start, end_seconds=end)


def phone(label, start, end, role='nucleus', **extra):
    return dict(phoneme=label, start_seconds=start, end_seconds=end, role=role, **extra)


def word(index, *phones, text='a', kind='english_word'):
    return dict(index=index, text=text, unit_kind=kind, line_index=1,
                start_seconds=phones[0]['start_seconds'], end_seconds=phones[-1]['end_seconds'],
                phonemes=list(phones))


def legacy_example(first_end):
    notes = [note(0., .36), note(.36, .49, 'tail')]
    chars = [word(5, phone('en/aa', .05, first_end)), word(6, phone('en/eh', .18, .26)),
             word(7, phone('en/ax', .30, .31))]
    return notes, {'characters': chars}


class ReducedNucleusTests(unittest.TestCase):
    def test_legacy_outputs_including_sensitivity_are_byte_identical(self):
        self.assertEqual(alignment.SHORT_NUCLEUS_POLICY, {
            'version': 1, 'minimum_observed_nucleus_seconds': .03,
            'minimum_covered_fraction': .5, 'only_after_strict_path_failed': True})
        # 旧版完整返回值。两例均有 10 毫秒核音，负向扰动后旧路径会失败。
        for end, digest in (
            (.13, '956b9ffc276a17ae2cb1b7d0728df5620c09c6251fd4feb551078df7173f873b'),
            (.09, '6acc4b5543986d308593c86f7f96f71794c6de6f374f30af754ebba64c84507e'),
        ):
            with self.subTest(end=end), patch.object(alignment, '_english_reduced_nuclei',
                                                      side_effect=AssertionError('旧路径越级')):
                result = align_multilingual_notes(*legacy_example(end))
                raw = json.dumps(result, ensure_ascii=False, separators=(',', ':')).encode()
                self.assertEqual(hashlib.sha256(raw).hexdigest(), digest)

    def test_chinese_short_nucleus_never_enters_third_level(self):
        for duration in (.01, .02, .029):
            chars = [word(0, phone('zh/a', .10, .18), text='啊', kind='character'),
                     word(1, phone('zh/e', .25, .25 + duration), text='呢', kind='character')]
            with self.subTest(duration=duration), patch.object(
                    alignment, 'expand_same_pitch', wraps=alignment.expand_same_pitch) as expand:
                with self.assertRaisesRegex(ValueError, '候选少于'):
                    align_multilingual_notes([note()], {'characters': chars})
                self.assertEqual([c.kwargs['allow_short_nuclei'] for c in expand.call_args_list], [False, True])

    def test_mixed_sentence_does_not_relax_chinese(self):
        chars = [word(0, phone('zh/a', .10, .18), text='啊', kind='character'),
                 word(1, phone('zh/e', .25, .27), text='呢', kind='character'),
                 word(2, phone('en/ax', 1., 1.01))]
        with self.assertRaisesRegex(ValueError, '候选少于'):
            align_multilingual_notes([note(), note(.9, 1.1, 'next')], {'characters': chars})

    def test_two_syllables_keep_word_index_and_measured_evidence_after_missing_word(self):
        missing = dict(index=4, text='I', unit_kind='english_word', start_seconds=None, end_seconds=None,
                       warnings=['tifa_alignment_rejected'])
        active = word(5, phone('en/w', .082, .152, 'voiced_initial'), phone('en/aa', .152, .212),
                      phone('en/n', .212, .232, 'voiced_initial'), phone('en/ax', .232, .242), text='Wanna')
        pieces, chars, issues = soft_lyrics([note(0., .331)], {'characters': [missing, active]})
        self.assertEqual([i['character_index'] for i in issues if i['type'] == 'lyric_unaligned'], [4])
        self.assertIsNone(chars[0]['start_seconds'])
        self.assertEqual(len(chars[1]['english_syllables']), 2)
        self.assertEqual([(p['lyric_index'], p['english_syllable_index']) for p in pieces], [(5, 0), (5, 1)])
        self.assertEqual([(p['start_seconds'], p['end_seconds']) for p in pieces], [(0., .212), (.212, .331)])
        for piece in pieces:
            detail = piece['word_alignment']
            self.assertTrue(detail['requires_review'])
            self.assertTrue(detail['strict_global_path_was_infeasible'])
            self.assertEqual(piece['short_nucleus_recovery'], detail['short_nucleus_recovery'])
            evidence, = detail['short_nucleus_recovery']
            self.assertEqual((evidence['character_index'], evidence['english_syllable_index']), (5, 1))
            self.assertEqual(evidence['recovery_level'], 3)
            self.assertTrue(evidence['short_nucleus_path_was_infeasible'])
            self.assertEqual(evidence['nucleus_phonemes'], ['en/ax'])
            self.assertAlmostEqual(evidence['nucleus_seconds'], .01)
            self.assertEqual(evidence['covered_nucleus_seconds'], evidence['nucleus_seconds'])
            variants = detail['sensitivity_alternatives']
            self.assertEqual([a['delta_seconds'] for a in variants if a.get('boundary_time_sensitive')], [-.08, .08])

    def test_weak_first_word_rescues_unreachable_path_despite_enough_segments(self):
        # 候选总数足够，但后两段只能挂到最后一个词。
        notes = [note(0., .4), note(1., 1.14, 'x'), note(1.14, 1.28, 'y')]
        chars = [word(7, phone('en/k', .003, .113, 'initial'), phone('en/aa', .113, .123),
                      phone('en/z', .123, .183, 'voiced_initial'), text="'Cause"),
                 word(8, phone('en/dh', .183, .233, 'voiced_initial'), phone('en/eh', .233, .313),
                      phone('en/z', .313, .433, 'voiced_initial'), text="there's"),
                 word(9, phone('en/iy', 1., 1.28), text='me')]
        lyrics = {'characters': chars}
        for mode in ({'_allow_short_nucleus_recovery': False}, {'_recover_short_nuclei': True}):
            with self.assertRaisesRegex(ValueError, '无法联合单调覆盖'):
                alignment.align_notes(notes, lyrics, **mode)
        with patch.object(alignment, 'expand_same_pitch', wraps=alignment.expand_same_pitch) as expand:
            result, _, _ = alignment.align_notes(notes, lyrics, check_sensitivity=False)
            self.assertEqual([(c.kwargs['allow_short_nuclei'], bool(c.kwargs['english_reduced_nuclei']))
                              for c in expand.call_args_list], [(False, False), (True, False), (True, True)])
        self.assertEqual([p['lyric_index'] for p in result], [7, 8, 9, 9])
        pieces, _, _ = align_multilingual_notes(notes, lyrics)
        self.assertEqual([p['end_seconds'] for p in pieces[:2]], [.183, .4])
        self.assertTrue(all(p['word_alignment']['requires_review'] for p in pieces[:2]))
        self.assertEqual(pieces[1]['short_nucleus_recovery'][0]['character_index'], 7)
        self.assertNotIn('short_nucleus_recovery', pieces[2])

    def test_english_by_unit_or_nucleus_namespace(self):
        for kind, label, duration in (('english_word', 'ax', .009), (None, 'en/ax', .02)):
            chars = [word(0, phone('en/eh', .1, .2)), word(1, phone(label, .25, .25 + duration), kind=kind)]
            pieces, _, _ = alignment.align_notes([note()], {'characters': chars}, check_sensitivity=False)
            self.assertEqual(len(pieces), 2)
            self.assertEqual(pieces[0]['short_nucleus_recovery'][0]['nucleus_phonemes'], [label])

    def test_tertiary_path_keeps_existing_short_nucleus_evidence(self):
        chars = [word(3, phone('en/aa', .10, .14)), word(4, phone('en/ax', .23, .24))]
        pieces, _, _ = align_multilingual_notes([note()], {'characters': chars})
        self.assertEqual(len(pieces), 2)
        for p in pieces:
            old, reduced = p['short_nucleus_recovery']
            self.assertEqual((old['character_index'], old['policy_version']), (3, 1))
            self.assertNotIn('recovery_level', old)
            self.assertEqual((reduced['character_index'], reduced['recovery_level']), (4, 3))
            self.assertEqual(p['word_alignment']['short_nucleus_recovery'], [old, reduced])

    def test_rejects_unmeasured_non_english_or_subframe_inputs(self):
        for phones in (
            [phone('en/ax', .25, .258)], [phone('en/ax', .25, .26, skipped=True)],
            [phone('en/ax', .25, .26, 'unknown')], [phone('en/n', .25, .26, 'voiced_initial')],
            [phone('zh/e', .25, .26)], [phone('en/ax', .25, .26), phone('zh/e', .26, .27)],
        ):
            with self.subTest(phones=phones), self.assertRaisesRegex(ValueError, '候选少于'):
                alignment.align_notes([note()], {'characters': [word(0, phone('en/eh', .1, .2)), word(1, *phones)]})

    def test_rejects_partial_coverage_and_sub_35ms_piece(self):
        # 第一例覆盖了核音中心和 90% 时长。第二例完整覆盖，但切点距尾端只有 34 毫秒。
        for end, left_end, start in ((.259, .15, .25), (.25, .212, .22)):
            chars = [word(0, phone('en/aa', .1, left_end)), word(1, phone('en/ax', start, start + .01))]
            with self.subTest(end=end), self.assertRaisesRegex(ValueError, '候选少于'):
                align_multilingual_notes([note(0., end)], {'characters': chars})

    def test_full_coverage_tolerates_only_endpoint_roundoff(self):
        end = 181.969977
        chars = [word(0, phone('en/aa', end - .16, end - .10)), word(1, phone('en/ax', end - .01, end))]
        rounded = math.nextafter(end, -math.inf)
        pieces, _, _ = align_multilingual_notes([note(end - .2, rounded)], {'characters': chars})
        evidence, = pieces[1]['short_nucleus_recovery']
        self.assertLess(evidence['covered_nucleus_seconds'], evidence['nucleus_seconds'])
        self.assertEqual(pieces[1]['end_seconds'], rounded)
        with self.assertRaisesRegex(ValueError, '候选少于'):
            align_multilingual_notes([note(end - .2, end - 1e-8)], {'characters': chars})

    def test_never_splits_across_an_intervening_unit_without_a_nucleus(self):
        chars = [word(0, phone('en/aa', .08, .16)), word(1, phone('en/n', .16, .20, 'initial')),
                 word(2, phone('en/ax', .22, .24))]
        with self.assertRaisesRegex(ValueError, '候选少于'):
            alignment.align_notes([note(0., .3), note(.3, .4, 'tail')], {'characters': chars})

    def test_input_errors_are_not_retried(self):
        notes, lyrics = legacy_example(.09)
        with patch.object(alignment, 'expand_same_pitch', side_effect=AssertionError('输入无效时不能拆分')):
            with self.assertRaisesRegex(ValueError, '来源或偏移不一致'):
                alignment.align_notes(notes, dict(lyrics, source={'sha256': 'a'}), {'source': {'sha256': 'b'}})
            lyrics['characters'][0]['phonemes'][0]['end_seconds'] = 0.
            with self.assertRaisesRegex(ValueError, '音素时间无效'):
                alignment.align_notes(notes, lyrics)


if __name__ == '__main__':
    unittest.main()
