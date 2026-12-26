"""只对严格字音归属引起的乐句量化冲突重试原有短核音策略。"""
from copy import deepcopy
import unittest
from unittest.mock import patch

import musical_decode as md
from phrase_rhythm import RhythmConflict


def fixture(tempo=120):
    # 四个字的实测边界，声母位置用模拟音素补足。
    def char(i, text, a, onset, b, vowel):
        return dict(index=i, line_index=0, text=text, start_seconds=a, end_seconds=b, phonemes=[
            dict(role='initial', phoneme='zh/initial', start_seconds=a, end_seconds=onset),
            dict(role='nucleus', phoneme=vowel, start_seconds=onset, end_seconds=b)])
    chars = [char(0, '草', 46.72, 46.86, 47.16, 'zh/ao'), char(1, '地', 47.16, 47.19, 47.24, 'zh/e'),
             char(2, '上', 47.24, 47.32, 47.92, 'zh/ang'), char(3, '绿', 48.19, 48.24, 48.63, 'zh/v')]
    bounds = [46.720, 47.237, 47.936, 48.197, 48.389, 48.651]
    notes = [dict(id=f'n{i}', start_seconds=bounds[i], end_seconds=bounds[i+1], pitch_midi=p,
                  is_rest=not p, confidence=.99) for i, p in enumerate((63, 61, 0, 65, 66))]
    source = dict(duration_seconds=51., sha256='synthetic')
    return (dict(notes=notes, configuration={}, source=source), dict(characters=chars, source=source),
            dict(duration_seconds=51., meter=dict(selected='4/4'), beat_times_seconds=[i*60/tempo for i in range(110)]))


class RhythmRecoveryTests(unittest.TestCase):
    def test_measured_short_vowel_before_breath_reaches_real_quantizer_twice(self):
        args = fixture()
        before = deepcopy(args)
        attempts = []
        original = md.musical_quantize

        def record(pieces, *others):
            attempts.append([p['lyric_index'] for p in pieces])
            return original(pieces, *others)

        with patch.object(md, 'musical_quantize', side_effect=record), \
             patch.object(md, 'acoustic_candidates', wraps=md.acoustic_candidates) as acoustic:
            result = md.decode(*args, verify_audio=False)
        acoustic.assert_called_once()
        self.assertEqual(attempts, [[0, 1, 2, 3], [0, 1, 2, 3, 3]])
        self.assertEqual(args, before)
        notes = result['quantized_notes']
        self.assertEqual([(p['lyric_index'], p['start_seconds'], p['end_seconds']) for p in notes], [
            (0, 46.72, 47.16), (1, 47.16, 47.237), (2, 47.237, 47.936),
            (3, 48.197, 48.389), (3, 48.389, 48.651)])
        self.assertEqual([p['source_note_id'] for p in notes], ['n0', 'n0', 'n1', 'n3', 'n4'])
        self.assertEqual([p['source_pitch_midi'] for p in notes], [63, 63, 61, 65, 66])
        self.assertTrue(all(p['playback_end_tick'] > p['playback_start_tick'] for p in notes))
        self.assertLess(notes[2]['end_tick'], notes[3]['start_tick'])
        for p in notes[:2]:
            w = p['word_alignment']
            self.assertTrue(w['requires_review'] and w['strict_path_rhythm_conflict'])
            self.assertNotIn('strict_global_path_was_infeasible', w)
            self.assertAlmostEqual(w['short_nucleus_recovery'][0]['nucleus_seconds'], .05)
        review, = [r for r in result['review_candidates'] if r['type'] == 'short_nucleus_recovery_after_rhythm_conflict']
        self.assertTrue(review['requires_review'])
        self.assertEqual([row['piece_id'] for row in review['short_nucleus_recovery']], [p['id'] for p in notes[:2]])

    def test_existing_feasible_strict_path_never_retries(self):
        a, lyrics, audio = fixture()
        lyrics['characters'] = [lyrics['characters'][i] for i in (0, 2, 3)]
        with patch.object(md, 'soft_lyrics', wraps=md.soft_lyrics) as align:
            result = md.decode(a, lyrics, audio, verify_audio=False)
        align.assert_called_once()
        self.assertFalse(any(p.get('short_nucleus_recovery') for p in result['quantized_notes']))

    def test_existing_recovery_is_not_repeated(self):
        args = fixture()
        args[0]['notes'] = args[0]['notes'][:4]
        with patch.object(md, 'soft_lyrics', wraps=md.soft_lyrics) as align, \
             patch.object(md, 'musical_quantize', side_effect=RhythmConflict('二级仍冲突')) as quant:
            with self.assertRaisesRegex(RhythmConflict, '二级仍冲突'):
                md.decode(*args, verify_audio=False)
        self.assertTrue(quant.call_args.args[0][0]['short_nucleus_recovery'])
        align.assert_called_once()

    def test_no_new_split_preserves_original_conflict(self):
        args = fixture()
        args[1]['characters'] = [args[1]['characters'][i] for i in (0, 2, 3)]
        with patch.object(md, 'musical_quantize', side_effect=RhythmConflict('原冲突')) as quant:
            with self.assertRaisesRegex(RhythmConflict, '原冲突'):
                md.decode(*args, verify_audio=False)
        quant.assert_called_once()

    def test_persistent_conflict_stops_after_one_retry(self):
        with patch.object(md, 'musical_quantize', side_effect=[RhythmConflict('首次'), RhythmConflict('二次')]) as quant:
            with self.assertRaisesRegex(RhythmConflict, '二次'):
                md.decode(*fixture(), verify_audio=False)
        self.assertEqual(quant.call_count, 2)

    def test_other_errors_do_not_retry(self):
        for where, error in [('musical_quantize', ValueError('参数错误')), ('classify', RhythmConflict('非量化冲突'))]:
            with self.subTest(where=where), patch.object(md, where, side_effect=error), \
                 patch.object(md, 'soft_lyrics', wraps=md.soft_lyrics) as align:
                with self.assertRaisesRegex(type(error), str(error)):
                    md.decode(*fixture(), verify_audio=False)
                align.assert_called_once()

    def test_forced_partial_english_recovery_uses_word_and_syllable_indices(self):
        from test_word_note_alignment import word, phone, note
        missing = dict(index=1, text='I', start_seconds=None, end_seconds=None)
        both = word(2, phone('en/aa', .10, .21), phone('en/ax', .21, .25))
        pieces, chars, issues = md.soft_lyrics([note()], {'characters': [missing, both]}, recover_short_nuclei=True)
        self.assertEqual(len(chars[1]['english_syllables']), 2)
        self.assertTrue(any(i['type'] == 'lyric_unaligned' and i['character_index'] == 1 for i in issues))
        for piece in pieces:
            evidence, = piece['short_nucleus_recovery']
            self.assertEqual((evidence['character_index'], evidence['english_syllable_index']), (2, 1))
            self.assertEqual(piece['word_alignment']['short_nucleus_recovery'], [evidence])
        both['phonemes'][-1]['end_seconds'] = .22
        with self.assertRaisesRegex(ValueError, '候选少于'):
            md.soft_lyrics([note()], {'characters': [both]}, recover_short_nuclei=True)


if __name__ == '__main__':
    unittest.main()
