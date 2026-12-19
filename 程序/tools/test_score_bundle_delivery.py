"""回传事务和七件套清单回归。"""
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
import pdf_delivery
from returned_catalogue import (HOST_PREFIX, PDF_ROLES, ROLE_SUFFIXES, SNAPSHOT, delivery_filename,
                                file_digest, role_pdf, validate_snapshot)
from score_versions import refresh_catalogue


class BundleDeliveryTest(unittest.TestCase):
    song = '歌手 - 歌名'

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.workspace = Path(temporary.name).resolve()
        self.root = self.workspace / '主机回传'
        self.folder = self.root / '乐谱' / self.song
        self.export = self.workspace / '本次导出'
        self.export.mkdir()
        self.sources = {}
        for role, suffix in ROLE_SUFFIXES.items():
            filename = role + Path(suffix).suffix
            path = self.export / filename
            path.write_bytes(self.body(role, 1))
            self.sources[role] = path
        self.pages = {self.sources[role]: 2 for role in PDF_ROLES}

    @staticmethod
    def body(role, version):
        return (b'%PDF-' if role in PDF_ROLES else b'') + f'{role} v{version}'.encode()

    def publish(self):
        return pdf_delivery.publish(self.workspace, self.song, self.export, self.sources, page_counts=self.pages)

    def test_legacy_read_standard_name_write_and_v2_links(self):
        self.folder.mkdir(parents=True)
        legacy = self.folder / f'{self.song}_吉他伴奏谱.pdf'
        legacy.write_bytes(b'%PDF-legacy')
        self.assertEqual(role_pdf(self.folder, self.song, 'guitar_pdf'), legacy)
        snapshot = self.publish()
        self.assertEqual(snapshot['version'], 2)
        self.assertEqual(snapshot['songs'], 1)
        self.assertEqual({f['role'] for f in snapshot['files']}, ROLE_SUFFIXES.keys())
        self.assertEqual(len(list(self.folder.iterdir())), 7)
        self.assertFalse(legacy.exists())
        self.assertEqual(json.loads((self.root / SNAPSHOT).read_bytes()), snapshot)
        self.assertEqual((self.root / '查阅.html').read_text('utf8'), snapshot['history_html'])
        self.assertIn('data-part="guitar"', snapshot['html'])
        self.assertIn('data-part="vocal"', snapshot['html'])
        self.assertIn(quote(HOST_PREFIX + self.song + '/' + delivery_filename(self.song, 'guitar_midi')),
                      snapshot['html'])
        self.assertIn('data-vocals-audio=', snapshot['library_html'])
        self.assertNotIn(quote(HOST_PREFIX), snapshot['library_html'])
        for record in snapshot['files']:
            self.assertEqual('pages' in record, record['role'] in PDF_ROLES)
            self.assertIn(record['role'], self.sources)

    def test_v2_rejects_missing_duplicate_and_invalid_paths(self):
        snapshot = self.publish()
        for edit in ('missing', 'duplicate', 'wrong_path', 'wrong_digest'):
            with self.subTest(edit=edit):
                bad = deepcopy(snapshot)
                if edit == 'missing':
                    bad['files'].pop()
                elif edit == 'duplicate':
                    duplicate = dict(bad['files'][0], path=f'乐谱/{self.song}/吉他伴奏谱.pdf')
                    bad['files'].append(duplicate)
                elif edit == 'wrong_path':
                    bad['files'][0]['path'] = f'乐谱/{self.song}/../吉他伴奏谱.pdf'
                else:
                    bad['files'][0]['sha256'] = 'not-a-digest'
                with self.assertRaises(ValueError):
                    validate_snapshot(bad)

    def test_last_metadata_failure_rolls_back_all_roles_and_history(self):
        self.publish()
        legacy = self.folder / '吉他伴奏谱.pdf'
        legacy.write_bytes(b'%PDF-legacy')
        paths = [*self.folder.iterdir(), self.root / SNAPSHOT, self.root / '查阅.html']
        before = {file: file.read_bytes() for file in paths}
        for role, path in self.sources.items():
            path.write_bytes(self.body(role, 2))
        original_replace = pdf_delivery.os.replace

        def fail_manifest(source, target):
            if Path(target) == self.root / SNAPSHOT:
                raise OSError('模拟清单替换失败')
            original_replace(source, target)

        with patch('pdf_delivery.os.replace', side_effect=fail_manifest), self.assertRaises(OSError):
            self.publish()
        self.assertEqual({file: file.read_bytes() for file in paths}, before)
        after = self.publish()
        self.assertEqual(len(after['files']), 7)
        self.assertFalse(legacy.exists())
        self.assertTrue(all((self.folder / delivery_filename(self.song, role)).read_bytes() == self.body(role, 2)
                            for role in ROLE_SUFFIXES))

    def test_retention_keeps_official_media_row(self):
        snapshot = self.publish()
        home = self.workspace / '全部乐谱.html'
        home.write_text(snapshot['html'], 'utf8')
        local_pdfs = [(path.relative_to(self.workspace).as_posix(), 1)
                      for role, path in self.sources.items() if role in PDF_ROLES]
        refresh_catalogue(self.workspace, self.song, local_pdfs)
        self.assertEqual(home.read_text('utf8'), snapshot['html'])

    def test_upgrade_waits_for_preexisting_seven_piece_sets(self):
        other = '歌手 - 旧曲'
        folder = self.root / '乐谱' / other
        folder.mkdir(parents=True)
        prior = dict(version=1, songs=1, files=[], html=(
            f'<tr data-score-key="{other}" data-search="{other}"><td>{other}</td></tr>'))
        for role in PDF_ROLES:
            path = folder / delivery_filename(other, role)
            path.write_bytes(self.body(role, 1))
            prior['files'].append(dict(path='乐谱/' + other + '/' + path.name, sha256=file_digest(path), pages=2))
        manifest = self.root / SNAPSHOT
        manifest.write_text(json.dumps(prior), 'utf8')
        prior_bytes = manifest.read_bytes()
        with self.assertRaises(FileNotFoundError):
            self.publish()
        self.assertEqual(manifest.read_bytes(), prior_bytes)
        self.assertFalse(self.folder.exists())
        for role in ROLE_SUFFIXES.keys() - set(PDF_ROLES):
            (folder / delivery_filename(other, role)).write_bytes(self.body(role, 1))
        snapshot = self.publish()
        self.assertEqual(snapshot['songs'], 2)
        self.assertEqual(len(snapshot['files']), 14)
        self.assertEqual({f['sha256'] for f in prior['files']},
                         {f['sha256'] for f in snapshot['files'] if f['song'] == other and f['role'] in PDF_ROLES})

    def test_worker_pdf_keeps_media_and_jpg_skips_it(self):
        import worker
        project = self.workspace / 'project.json'
        project.write_text('{}', 'utf8')
        task_path = self.workspace / 'task.json'
        task = dict(title=self.song, project_path=str(project), inputs={'audio': str(self.workspace / 'demo.wav')})
        destination = self.workspace / '桌面导出'
        program = self.workspace / '程序'

        missing_role = None

        def print_fixture(args, log):
            output = Path(args[args.index('--output') + 1])
            output.mkdir()
            files = []
            if '--skip-audio' not in args:
                for role, source in self.sources.items():
                    if role == missing_role:
                        continue
                    path = output / source.name
                    path.write_bytes(source.read_bytes())
                    kind = {'.pdf': 'pdf', '.mid': 'midi', '.mp3': 'audio'}[path.suffix]
                    files.append(dict(kind=kind, role=role, path=path.name, sha256=worker.sha(path)))
            jpg = output / 'page.jpg'
            jpg.write_bytes(b'image')
            files.append(dict(kind='jpg', path=jpg.name, sha256=worker.sha(jpg)))
            worker.write(output / 'desktop_export.json',
                         dict(passed=True, files=files, guitar={'pages': 2}, vocal={'pages': 2}))
            played = output.parent / 'performance/project.json'
            worker.write(played, {'title': self.song})
            worker.write(played.parent / 'guitar/repeat_plan.json', {'bars': 12})
            worker.write(output / '吉他伴奏谱/verification.json', {'performance_project': str(played)})

        with (patch.multiple(worker, ROOT=program, WORKSPACE=self.workspace, sys=SimpleNamespace(platform='linux')),
              patch.object(worker, 'task_path', return_value=task_path),
              patch.object(worker, 'read_task', return_value=task),
              patch.object(worker, 'versions', return_value=[{'path': str(project)}]),
              patch.object(worker, 'song_name', return_value=self.song),
              patch.object(worker, 'remember_version'), patch.object(worker, 'recycle'),
              patch.object(pdf_delivery, 'publish', wraps=pdf_delivery.publish) as publish):
            for kind, count in (('pdf', 7), ('jpg', 1)):
                operation = SimpleNamespace(request=dict(format=kind, destination=str(destination)), result={},
                                            update=lambda *a: None, command=print_fixture)
                worker.export(operation, task_path)
                folder = Path(operation.result['export_folder'])
                self.assertEqual(len(list(folder.iterdir())) - 1, count)  # 除曲谱信息.json
            self.assertEqual(publish.call_count, 1)
            self.assertEqual(publish.call_args.args[3].keys(), ROLE_SUFFIXES.keys())
            protected = (self.root / SNAPSHOT).read_bytes()
            staged = SimpleNamespace(request=dict(format='pdf', destination=str(destination), stage_v3=True),
                                     result={}, update=lambda *a: None, command=print_fixture)
            with patch.object(worker, 'remember_version') as register:
                worker.export(staged, task_path)
                register.assert_not_called()
            info = Path(staged.result['staged_v3'])
            prepared = info.parent / 'prepared'
            self.assertEqual(worker.read(info)['performance_sha256'], worker.sha(prepared / 'project.json'))
            self.assertEqual(worker.read(info)['route_sha256'], worker.sha(prepared / 'guitar/repeat_plan.json'))
            self.assertEqual(publish.call_count, 1)
            self.assertEqual((self.root / SNAPSHOT).read_bytes(), protected)
            exports = set(destination.iterdir())
            missing_role = 'vocals_audio'
            operation = SimpleNamespace(request=dict(format='pdf', destination=str(destination)), result={},
                                        update=lambda *a: None, command=print_fixture)
            with self.assertRaisesRegex(ValueError, '正式导出缺少七件套'):
                worker.export(operation, task_path)
            self.assertEqual(publish.call_count, 1)
            self.assertEqual((self.root / SNAPSHOT).read_bytes(), protected)
            self.assertEqual(set(destination.iterdir()), exports)


if __name__ == '__main__':
    unittest.main()
