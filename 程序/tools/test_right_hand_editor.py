import tempfile
import unittest
import io
import json
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from guitar_grip_policy import grip_position_path
from guitar_pattern_selection import _prepare_shift
from workspace_location import local_path


class RightHandTests(unittest.TestCase):
    def test_explicit_delivery_updates_triplet_but_jpg_keeps_all_audio_and_midi(self):
        from right_hand_delivery import deliver
        from publish_local_right_hand import GUITAR_SUFFIXES, digest

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            program, label = root/'程序', '歌手 - 歌名'
            returned = root/'成品乐谱/服务器回传'
            song = returned/'乐谱'/label
            song.mkdir(parents=True)
            files = root/'print/files'
            files.mkdir(parents=True)
            source = root/'project.json'
            source.write_text('{}')
            printed = files/'printed.pdf'
            image = files/'page.jpg'
            printed.write_bytes(b'%PDF-printed')
            image.write_bytes(b'JPG')
            entries = {}
            for role, suffix in GUITAR_SUFFIXES.items():
                target = song/f'{label}_{suffix}'
                target.write_bytes(role.encode())
                entries[role] = dict(role=role, song=label, path=target.relative_to(returned).as_posix(),
                                     sha256=digest(target))
            originals = [song/f'{label}_{suffix}.mp3' for suffix in ('原曲伴奏', '原唱', '单人声')]
            for audio in originals:
                audio.write_bytes(audio.name.encode())
            original_hashes = [digest(p) for p in originals]
            (returned/'全部乐谱.download.json').write_text(
                json.dumps(dict(version=2, files=list(entries.values()))), encoding='utf-8')
            job = dict(status='complete', explicit_delivery=True, pages=1, source=str(source),
                       source_hashes={str(source):digest(source)}, performance_project=str(source),
                       performance_sha256=digest(source), outputs={'pdf':printed.name},
                       output_hashes={printed.name:digest(printed)})
            queue = SimpleNamespace(get=lambda *args: job, file=lambda *args, page=None: image if page else printed)
            editor = SimpleNamespace(print_queue=queue, print_source=lambda body: source,
                                     load=lambda identity: {'project': {}})
            request = dict(project_id='song', job_id='saved')

            def render(project, output, name, *, guitar_only):
                self.assertEqual(project, source)
                self.assertTrue(guitar_only)
                result = {}
                for role in ('guitar_midi', 'guitar_audio'):
                    result[role] = output / GUITAR_SUFFIXES[role]
                    result[role].write_bytes(printed.read_bytes() + role.encode())
                return result

            with (patch('right_hand_delivery.destination', return_value=(song, True)),
                  patch('score_audio_delivery.deliver', side_effect=render) as generate):
                for kind in ('pdf', 'all'):
                    printed.write_bytes(f'%PDF-{kind}'.encode())
                    job['output_hashes'][printed.name] = digest(printed)
                    result = deliver(editor, program, dict(request, format=kind))['paths']
                    self.assertEqual(set(result), {'pdf', 'midi', 'audio'} | ({'jpg'} if kind == 'all' else set()))
                    paths = {role:song/f'{label}_{suffix}' for role, suffix in GUITAR_SUFFIXES.items()}
                    marker = json.loads(paths['guitar_pdf'].with_suffix('.本机选法.json').read_bytes())
                    self.assertEqual(marker['server_sha256'], {role: item['sha256'] for role, item in entries.items()})
                    self.assertEqual(marker['local_sha256'], {role: digest(path) for role, path in paths.items()})
                keep = {path:digest(path) for path in paths.values()}
                self.assertEqual(set(deliver(editor, program, dict(request, format='jpg'))['paths']), {'jpg'})
                self.assertEqual(generate.call_count, 2)
                self.assertEqual(keep, {path:digest(path) for path in paths.values()})
                self.assertEqual(original_hashes, [digest(p) for p in originals])

    def test_bound_add9_uses_reviewed_grip_only_when_required(self):
        from guitar_pattern_selection import _shape
        old = {'configuration': {'song_grips_version': 1}}
        for capo in (0, 2):
            root = 5 + capo
            chord = {'name': ('Fadd9' if capo == 0 else 'Gadd9'), 'quality': 'add9',
                     'root_pc': root, 'bass_pc': root,
                     'pitch_classes': [(root + step) % 12 for step in (0, 4, 7, 2)]}
            def choose(tokens, version):
                return _shape(chord, capo, tokens, old, 0, library_version=version)[0]['frets']
            with self.subTest(capo=capo), patch('approved_guitar_grips.approved', return_value=None):
                self.assertEqual(choose(['B','2','1'], 1), choose(['B','2','1'], 2))
                with self.assertRaises(ValueError):
                    choose(['B','4','3','2'], 1)
                reviewed = {'4':3, '3':2, '2':1, '1':3}
                self.assertEqual(choose(['B','4','3','2'], 2), reviewed)
                sweep = choose(['DA'], 2)
                self.assertEqual(sweep,choose(['DA'], 1))
                from guitar_pattern_selection import _strings
                self.assertEqual(_strings('DA',{'frets':sweep},6),[6,5,3,2,1])

    def test_editor_page_contains_its_matching_player_before_the_editor(self):
        from guitar_pattern_ranges_ui import page_bundle
        build, page = page_bundle('first-test-session')
        other, second = page_bundle('second-test-session')
        self.assertEqual(build,other)
        self.assertNotIn('first-test-session',second)
        self.assertNotIn('<script src=',page)
        self.assertLess(page.index('window.rightSongPlayer='),page.index('const player=window.rightSongPlayer'))
        self.assertNotIn('试听当前片段',page)

    def test_launcher_rejects_old_service_in_same_project(self):
        from start_guitar_pattern_preview import ROOT, LaunchError, health_ready
        from guitar_pattern_ranges_ui import page_bundle
        health = {'application':'guitar_right_hand_editor','workspace_root':str(ROOT),'version':2}
        with patch('urllib.request.build_opener') as opener:
            opener.return_value.open.return_value = io.BytesIO(json.dumps(health).encode())
            with self.assertRaises(LaunchError):
                health_ready(8766)
            health.update(version=4,web_build=page_bundle('')[0])
            opener.return_value.open.return_value = io.BytesIO(json.dumps(health).encode())
            self.assertTrue(health_ready(8766))

    def test_shift_releases_only_new_fretted_tails(self):
        vocal = {'timing':{'knots':[{'quarter':0,'seconds':0},{'quarter':4,'seconds':2}],
                           'score_start_quarter':0},'statistics':{'bar_ticks':1920,'total_ticks':1920}}
        notes = [dict(id=name, string=string, fret=fret, start_tick=start, end_tick=end,
                      selection_action_id=name) for name,string,fret,start,end in
                 [('bass',5,2,0,480),('third',3,2,240,480),('upper',1,5,480,960)]]
        charts = [dict(id='before',start_tick=0,end_tick=480,frets={'5':2,'3':2}),
                  dict(id='after',start_tick=480,end_tick=960,frets={'6':8,'5':7,'1':5})]
        guitar = {'configuration':{}, 'notes':notes, 'fingering_diagrams':charts}
        failure = grip_position_path(guitar,vocal)
        self.assertEqual((failure['reason'],failure['tick']),('complete_grip_position_rate',480))
        self.assertIsNone(_prepare_shift(guitar,vocal,failure,{'third'}))
        trial,check,edit = _prepare_shift(guitar,vocal,failure,{'third','bass'})
        self.assertTrue(check['valid'])
        self.assertEqual(edit['note_ids'],['bass','third'])
        self.assertEqual([n['end_tick'] for n in notes],[480,480,960])
        self.assertEqual([n['start_tick'] for n in trial['notes']],[0,240,480])
        self.assertGreaterEqual(trial['notes'][1]['end_tick']-240,120)

    def test_old_cache_path_requires_a_unique_matching_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)/'程序'
            name = 'v1_0123456789abcdef_22050_512_24_96.npz'
            old = root.parent/'test_outputs/accompaniment_runs/desktop/task/arrangement/features'/name
            for song in ('one','two'):
                copied = root.parent/'可编辑工程'/song/'task/arrangement/features'/name
                copied.parent.mkdir(parents=True)
                copied.write_bytes(b'example')
                self.assertEqual(local_path(old,root).resolve(),(copied if song=='one' else old).resolve())


if __name__ == '__main__':
    unittest.main()
