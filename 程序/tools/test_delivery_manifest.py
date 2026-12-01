"""实际文件清单及三个生成出口的回归检查；昂贵的音乐计算用替身隔离。"""
import ast
import hashlib
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import delivery_manifest
from delivery_manifest import write_manifest


TOOLS = Path(__file__).resolve().parent


def read(path):
    return json.loads(Path(path).read_text(encoding='utf-8'))


def save(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')


def source_function(filename, name):
    tree = ast.parse((TOOLS / filename).read_text(encoding='utf-8-sig'))
    return next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == name)


def run_source_nodes(nodes, namespace):
    # Execute the actual selected source statements, including their imports and return.
    fn = ast.FunctionDef(name='actual_exit', args=ast.arguments(posonlyargs=[], args=[], kwonlyargs=[], kw_defaults=[], defaults=[]),
                         body=nodes, decorator_list=[])
    tree = ast.fix_missing_locations(ast.Module(body=[fn], type_ignores=[]))
    exec(compile(tree, '<actual-generation-exit>', 'exec'), namespace)
    return namespace['actual_exit']()


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def assert_complete(self, root, variable=True):
        manifest = read(root / 'manifest.json')
        expected = {p.relative_to(root).as_posix(): p for p in root.rglob('*') if p.is_file() and p != root / 'manifest.json'}
        self.assertEqual({r['path'] for r in manifest['files']}, set(expected))
        self.assertEqual(len(manifest['files']), len(expected))
        for row in manifest['files']:
            data = expected[row['path']].read_bytes()
            self.assertEqual(row['sha256'], hashlib.sha256(data).hexdigest())
            self.assertEqual(row['bytes'], len(data))
        if variable:
            self.assertEqual(manifest['exporter'], 'variable_measure_timeline')
        else:
            self.assertNotIn('exporter', manifest)
        return manifest

    def seed(self):
        save(self.root / 'project.json', {'title': '示例曲'})
        (self.root / 'guitar').mkdir()
        (self.root / 'guitar/谱面.html').write_text('原谱面', encoding='utf-8')
        (self.root / 'guitar/score.mid').write_bytes(bytes(range(256)))

    def test_all_final_nested_and_binary_files_are_listed(self):
        self.seed()
        save(self.root / 'guitar/manifest.json', {'nested': True})
        save(self.root / 'manifest.json', {'old': True})
        write_manifest(self.root, exporter='variable_measure_timeline')
        self.assert_complete(self.root)

    def test_performing_edition_keeps_the_underlying_validation_route(self):
        for filenames, expected in ((['export_validation.json'],'variable_measure_timeline'), (['validation.json'],None)):
            legacy = {'exporter':'guitar_performing_score','files':[{'path':p} for p in filenames]}
            self.assertEqual(delivery_manifest.base_exporter(legacy),expected)
        for filenames in ([],['validation.json','export_validation.json']):
            with self.assertRaises(ValueError):
                delivery_manifest.base_exporter({'exporter':'guitar_performing_score','files':[{'path':p} for p in filenames]})

    def test_refresh_uses_final_project_and_visible_page(self):
        self.seed()
        write_manifest(self.root)
        save(self.root / 'project.json', {'title': '示例曲', 'review': 'needs_review'})
        (self.root / 'guitar/谱面.html').write_text('待校对：最终谱面', encoding='utf-8')
        write_manifest(self.root)
        self.assert_complete(self.root, variable=False)

    def test_empty_output_is_rejected_and_old_manifest_preserved(self):
        save(self.root / 'manifest.json', {'previous': True})
        with self.assertRaisesRegex(ValueError, '空清单'):
            write_manifest(self.root)
        self.assertEqual(read(self.root / 'manifest.json'), {'previous': True})

    def test_failed_atomic_replace_preserves_old_manifest_and_cleans_own_temp(self):
        self.seed()
        save(self.root / 'manifest.json', {'previous': True})
        with patch.object(delivery_manifest.os, 'replace', side_effect=OSError('write failed')):
            with self.assertRaises(OSError):
                write_manifest(self.root)
        self.assertEqual(read(self.root / 'manifest.json'), {'previous': True})
        self.assertEqual(list(self.root.glob('.manifest-*.tmp')), [])

    def branch_environment(self, review=True, piano=False, fail_export=False):
        root = self.root
        def revise(staged, output, features):
            self.seed()
            return {'output': str(output)}
        def export(project, output, instruments):
            if fail_export:
                raise ValueError('actual export failed')
            for instrument in instruments:
                (output / instrument).mkdir(exist_ok=True)
                (output / instrument / 'score.mid').write_bytes(b'real bytes for ' + instrument.encode())
                (output / instrument / 'score.html').write_text('谱面', encoding='utf-8')
            save(output / 'export_validation.json', {'valid': True, 'status': 'actual_artifacts_passed'})
            return {'instruments': instruments}
        def stamp(project, issues):
            project['review'] = 'needs_review'
        def annotate(output):
            (output / 'guitar/score.html').write_text('待校对：最终谱面', encoding='utf-8')
            (output / '新增说明.txt').write_text('说明', encoding='utf-8')
        arrangements = {'guitar': {'configuration': {'common_grip_preference_version': 2}}}
        if piano:
            arrangements['piano'] = {}
        modules = {'revise_guitar_patterns': SimpleNamespace(revise=revise),
                   'export_timing_revision': SimpleNamespace(export_revision=export),
                   'draft_music_review': SimpleNamespace(stamp_draft=stamp, annotate_delivery=annotate)}
        namespace = dict(Path=Path, fresh_music=True, args=SimpleNamespace(edited_project=None, analysis_dir=root/'analysis', report=None),
                         vocal={'timing': {'meter': [4, 4]}}, arrangements=arrangements, shared={}, output=root,
                         source_revision_input=lambda *args: root/'stage.json', review_draft=review, draft_issues=[],
                         read_json=read, save_json=save)
        return namespace, modules

    def rain_branch(self, **kwargs):
        function = source_function('generate_accompaniment.py', 'generate')
        branch = next(n for n in function.body if isinstance(n, ast.If) and 'common_grip_preference_version' in ast.unparse(n.test))
        namespace, modules = self.branch_environment(**kwargs)
        with patch.dict(sys.modules, modules):
            return run_source_nodes([branch], namespace)

    def test_actual_rain_review_branch_writes_after_final_annotations(self):
        self.rain_branch()
        manifest = self.assert_complete(self.root)
        self.assertIn('新增说明.txt', {r['path'] for r in manifest['files']})
        self.assertEqual(read(self.root/'project.json')['review'], 'needs_review')

    def test_actual_four_beat_branch_without_review_also_has_manifest(self):
        self.rain_branch(review=False)
        self.assert_complete(self.root)

    def test_actual_four_beat_branch_includes_piano_when_selected(self):
        self.rain_branch(piano=True)
        manifest = self.assert_complete(self.root)
        self.assertIn('piano/score.mid', {r['path'] for r in manifest['files']})

    def test_failed_export_does_not_become_manifest_success(self):
        with self.assertRaisesRegex(ValueError, 'actual export failed'):
            self.rain_branch(fail_export=True)
        self.assertFalse((self.root/'manifest.json').exists())

    def test_actual_first_source_exit_includes_final_report_and_annotations(self):
        self.seed()
        fn = source_function('first_generation_delivery.py', 'finish_first_delivery')
        start = next(i for i,n in enumerate(fn.body) if isinstance(n, ast.If) and ast.unparse(n.test)=='review_draft')
        namespace, modules = self.branch_environment()
        namespace.update(project=read(self.root/'project.json'), project_path=self.root/'project.json', coverage={'valid': True}, result={'valid': True}, deepcopy=lambda x: list(x))
        with patch.dict(sys.modules, modules):
            run_source_nodes(fn.body[start:], namespace)
        manifest = self.assert_complete(self.root)
        self.assertIn('first_generation_delivery.json', {r['path'] for r in manifest['files']})
        self.assertIn('新增说明.txt', {r['path'] for r in manifest['files']})

    def test_actual_regular_exit_keeps_regular_schema_and_includes_validation(self):
        self.seed()
        fn = source_function('generate_accompaniment.py', 'generate')
        start = next(i for i,n in enumerate(fn.body) if isinstance(n, ast.Expr) and ast.unparse(n.value).startswith("save_json(output / 'validation.json'"))
        nodes = fn.body[start:start+3]
        run_source_nodes(nodes, dict(output=self.root, result={'valid': True}, save_json=save))
        manifest = self.assert_complete(self.root, variable=False)
        self.assertIn('validation.json', {r['path'] for r in manifest['files']})


if __name__ == '__main__':
    unittest.main(verbosity=2)
