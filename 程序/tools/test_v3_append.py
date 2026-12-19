"""Append a ten-file song, with rollback including the two editable scores."""
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch
import test_piano_v2_delivery as fixtures
from pdf_delivery import publish_new_v3
from returned_catalogue import V3_SUFFIXES, SNAPSHOT, file_digest


class NewSongTests(TestCase):
    def test_commit_rollback_and_stale_digest(self):
        f = fixtures.DeliveryTests()
        f.setUp()
        self.addCleanup(f.doCleanups)
        prior = f.install()
        before = file_digest(f.root/SNAPSHOT)
        folder = f.base/'new'
        folder.mkdir()
        song = '新歌手 - 三拍'
        files = {k:folder/v for k,v in V3_SUFFIXES.items()}
        scores = {k:folder/('score'+k) for k in ('.musicxml','.mxl')}
        hashes = {}
        for role, path in {**files, **scores}.items():
            path.write_bytes(b'%PDF-'+role.encode())
            hashes[role] = file_digest(path)
        pages = {k:4 for k in files if k.endswith('_pdf')}
        args = f.base, song, files, scores, hashes, pages, before
        expected = publish_new_v3(*args, dry_run=True)
        self.assertEqual(expected['files'][:20], prior['files'])
        self.assertEqual(expected['editors'], prior['editors'])
        self.assertFalse((f.library/song).exists())
        original = os.replace
        def fail_last(src, dst):
            if Path(dst) == f.root/SNAPSHOT:
                raise OSError('last step failed')
            original(src, dst)
        old = {p:file_digest(p) for p in f.root.rglob('*') if p.is_file()}
        with patch('os.replace',side_effect=fail_last), self.assertRaises(OSError):
            publish_new_v3(*args)
        self.assertEqual(old,{p:file_digest(p) for p in f.root.rglob('*') if p.is_file()})
        self.assertFalse((f.library/song).exists())
        self.assertFalse((f.base/'钢琴工程归档'/song).exists())
        self.assertEqual(publish_new_v3(*args),expected)
        self.assertEqual(len(list((f.library/song).iterdir())),10)
        self.assertEqual(len(list((f.base/'钢琴工程归档'/song).iterdir())),2)
        with self.assertRaises(ValueError):
            publish_new_v3(*args)


class VoicePlanTests(TestCase):
    def test_bound_lead_preserves_attack_and_hand_is_replanned(self):
        from test_fresh_instrumental_rhythm import FreshRhythmTests
        from guitar_instrumental_expression import derive_expression
        from accompaniment_arrange import validate_playability
        from accompaniment_analysis import SongClock
        s,v,g,settings = FreshRhythmTests().material()
        g['configuration'].update(instrumental_rhythm_version=2, maximum_fret=12)
        g['hand_positions'] = [dict(tick=0,position=5)]
        g['notes'][0]['role'] = 'instrumental_melody'
        g['guitar_voice_plan'] = {'articulation':{'core_ids':['n']}}
        played, report = derive_expression(s,v,g,settings)
        self.assertEqual([(n['start_tick'], n['end_tick']) for n in played['notes']],[(120,480)])
        self.assertIn('replanned_positions',report)
        self.assertTrue(validate_playability(played,SongClock(v))['valid'])
        self.assertEqual(g['hand_positions'][0]['position'],5)

    def test_shared_attack_retains_lead_without_stale_fill(self):
        from test_fresh_instrumental_rhythm import FreshRhythmTests
        from guitar_instrumental_expression import derive_expression
        s,v,g,settings = FreshRhythmTests().material()
        g['configuration']['instrumental_rhythm_version']=2
        lead=dict(g['notes'][0],id='fixed',role='instrumental_melody',string=1,fret=0,pitch_midi=64)
        g['notes'].append(lead)
        g['guitar_voice_plan']={'articulation':{'core_ids':['fixed']}}
        g['attack_events'][0]['note_ids'].append('fixed')
        played,_=derive_expression(s,v,g,settings)
        starts={n['id']:n['start_tick'] for n in played['notes']}
        self.assertEqual(starts['fixed'],120)
        self.assertNotEqual(starts.get('n'),120)
        self.assertEqual(next(e for e in played['attack_events'] if e['start_tick']==120)['note_ids'],['fixed'])
        for e in played['attack_events']:
            for k in e['note_ids']:
                self.assertEqual(starts[k],e['start_tick'])

    def test_reexport_removes_only_superseded_measure_range(self):
        from tempfile import TemporaryDirectory
        from export_timing_revision import _retire_old_voice_rows
        with TemporaryDirectory() as directory:
            rows=Path(directory)
            keep={'voice_001_003.svg','voice_004_006.svg'}
            other={'voice_custom.svg','repeat_003.svg'}
            for filename in keep|other|{'voice_004_007.svg'}:
                (rows/filename).write_text('original')
            _retire_old_voice_rows(rows,keep)
            self.assertEqual({p.name for p in rows.iterdir()},keep|other)

    def test_full_recording_keeps_audio_after_printed_end(self):
        from test_score_audio_delivery import project_with
        from score_audio_delivery import audio_frames, SongClock
        voice=project_with([])['accepted_vocal_project']
        voice['audio_analysis']={'duration_seconds':6.0}
        clock=SongClock(voice)
        self.assertEqual(audio_frames(clock,full_recording=True),round((6.0-.05)*44100))
        self.assertLess(audio_frames(clock),audio_frames(clock,full_recording=True))
        voice['audio_analysis']['duration_seconds']=5.0
        self.assertEqual(audio_frames(clock),audio_frames(clock,full_recording=True))
