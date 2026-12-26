"""Windows offline tests. All mutations are confined to temporary directories."""
import gzip
from hashlib import sha256
import importlib.util
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from zipfile import ZipFile

import soundfile as sf

import publish_new_song as new
import pdf_delivery as delivery
import worker
import instrumental_finalization_v2 as final
from piano_v2_source import RECEIVED, ROOT
from returned_catalogue import SNAPSHOT, delivery_filename, file_digest, follow_assets, follow_id
from score_follow_sources import _release
from test_cbr_audio_sync import LIVE, historical_snapshot
from test_score_follow_delivery import tree

SILVER = '孙燕姿 - 银泰'
REFERENCE, = (ROOT/'可编辑工程'/SILVER).glob('*/release_v33')
SONG = '测试歌手 - 第一首 (Live)'


def encoded(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode()


class Policy(unittest.TestCase):
    def test_linux_pdf_packages_fallback(self):
        with TemporaryDirectory() as tmp, patch.dict('sys.modules'):
            printer = Path(tmp)/'print/bin/python'
            version = new.sys.version_info
            packages = printer.parents[1]/f'lib/python{version.major}.{version.minor}/site-packages'
            packages.mkdir(parents=True)
            (packages/'pypdfium2.py').touch()
            model = Path(tmp)/'model'
            model.mkdir()
            new.sys.modules.pop('pypdfium2', None)
            with (patch.object(new.platform_runtime, 'PRINT_PYTHON', printer),
                  patch.object(new.sys, 'path', [str(model)]),
                  patch.object(new.sys, 'platform', 'linux')):
                new._ensure_pdf_packages()
                new._ensure_pdf_packages()
                self.assertEqual(new.sys.path, [str(model), str(packages)])
                self.assertEqual(Path(new.sys.modules['pypdfium2'].__file__), packages/'pypdfium2.py')
                new.sys.path.pop()
                new._ensure_pdf_packages()
                self.assertEqual(new.sys.path, [str(model)])

    def test_cli_and_worker_request(self):
        spec = importlib.util.spec_from_file_location('server', ROOT/'服务器制谱.py')
        server = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(server)
        with TemporaryDirectory() as tmp:
            folder = Path(tmp).resolve()
            audio, lyrics = folder/'sample.wav', folder/'sample.txt'
            audio.touch()
            lyrics.touch()
            args = [str(audio), str(lyrics)]
            with patch.object(server, 'publish_new_song') as publish, patch.object(server, 'run_worker') as run:
                server.main(args)
                req = publish.call_args.args[1]
                self.assertEqual(req['separation_policy'], 'roformer_htdemucs_v2')
                self.assertEqual((req['accompaniment_policy_version'], req['ymt3_policy']), ('3.12','required'))
                staged = new.stage_request(req, folder)
                self.assertEqual(staged['separation_policy'], 'roformer_htdemucs_v2')
                self.assertTrue(staged['stage_v3'])
                self.assertEqual(staged['destination'], str(folder))
                server.main([*args,'--stage-v3','--stage-dir',str(folder)])
                self.assertEqual(run.call_args.args[1]['accompaniment_policy_version'],'3.12')
                self.assertEqual(run.call_args.args[1]['separation_policy'], 'roformer_htdemucs_v2')
                server.main([*args, '--stage-v3', '--separation-policy', 'htdemucs_v1'])
                self.assertEqual(run.call_args.args[1]['separation_policy'], 'htdemucs_v1')
                server.main([*args, '--stage-v3', '--stage-dir', str(folder), '--accompaniment-policy', '3.3'])
                self.assertEqual(run.call_args.args[1]['accompaniment_policy_version'], '3.3')
                self.assertEqual(new.stage_request(run.call_args.args[1],folder)['accompaniment_policy_version'], '3.3')
                self.assertTrue(run.call_args.args[1]['stage_v3'])
                for version in ('3.3','3.4','3.5','3.6','3.7','3.8','3.9','3.10','3.11','3.12'):
                    server.main([*args,'--stage-v3','--stage-dir',str(folder),'--accompaniment-policy',version])
                    self.assertEqual(run.call_args.args[1]['accompaniment_policy_version'],version)
                    explicit = new.stage_request(dict(req,accompaniment_policy_version=version),folder)
                    self.assertEqual(worker.requested_accompaniment_policy(explicit),version)
                publish.assert_called_once()
                task = folder/'task.json'
                new.save(task, dict(inputs=dict(audio=str(audio), lyrics=str(lyrics))))
                server.main([*args, '--resume-task', str(task)])
                self.assertNotIn('accompaniment_policy_version', run.call_args.args[1])
                self.assertNotIn('separation_policy', run.call_args.args[1])
                self.assertEqual(run.call_args.args[1]['ymt3_policy'], 'auto')
                server.main([*args,'--resume-task',str(task),'--rearrange','--stage-v3'])
                self.assertEqual(run.call_args.args[1]['accompaniment_policy_version'],'3.12')
                server.main([*args,'--resume-task',str(task),'--rearrange','--publish-v3'])
                refresh = publish.call_args.args[1]
                self.assertEqual((refresh['action'],refresh['accompaniment_policy_version'],refresh['ymt3_policy']),
                                 ('rearrange','3.12','required'))
                self.assertNotIn('separation_policy', refresh)
            self.assertEqual(worker.requested_accompaniment_policy(dict(action='generate', stage_v3=True)), '3.12')
            self.assertEqual(worker.requested_accompaniment_policy(dict(action='generate')), '3.12')
            self.assertEqual(worker.requested_accompaniment_policy(dict(action='rearrange')), '3.12')
            self.assertIsNone(worker.requested_accompaniment_policy(dict(action='resume', stage_v3=True)))
            with self.assertRaises(ValueError):
                worker.requested_accompaniment_policy(dict(accompaniment_policy_version='invalid'))
            op = SimpleNamespace(request=dict(staged, ymt3_policy='off'))
            worker.prepare_transcription(op, None, folder)
            self.assertEqual(op.transcription_env['SMG_ACCOMPANIMENT_POLICY_VERSION'], '3.12')
            with patch.dict(os.environ, op.transcription_env), patch.object(final, 'prepare_default_instrumentals') as prepare:
                with self.assertRaisesRegex(ValueError, '3.3'):
                    final.finish_generated_guitar({'arrangements':{'guitar':{'notes':[]}}}, folder, folder)
                self.assertEqual(prepare.call_args.kwargs['accompaniment_policy_version'], '3.12')
                self.assertEqual(prepare.call_args.kwargs['voice_policy_version'], '3.3')

    def test_missing_both_policy_fields_and_invalid_cache(self):
        ir = dict(source_backend='polyphonic_v3_ymt3', voice_policy_version='3.2', cache_sha256='a'*64)
        evidence = dict(voice_policy_version='3.2', melody=dict(polyphonic_ir=ir))
        report = dict(voice_policy_version='3.2', replay=dict(evidence=evidence))
        project = dict(instrumental_arrangement_v2=report)
        op = SimpleNamespace(request=dict(accompaniment_policy_version='3.3'))
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'project.json'
            new.save(path, project)
            with self.assertRaisesRegex(ValueError, '3.3'):
                worker.check_accompaniment_policy(op, path)
            for item in report, evidence:
                item['accompaniment_policy_version'] = '3.3'
            self.assertEqual(final.require_v33_project(project), ir)
            for obj, key, bad in [(ir,'cache_sha256',''), (ir,'source_backend','polyphonic_v3_basic_pitch'),
                                  (report,'voice_policy_version','3.1'), (evidence,'accompaniment_policy_version',None)]:
                with patch.dict(obj, {key:bad}), self.assertRaises(ValueError):
                    final.require_v33_project(project)
            with patch.dict(os.environ, {}, clear=True), patch.object(final, 'prepare_default_instrumentals') as prepare:
                with self.assertRaisesRegex(ValueError,r'伴奏 3\.12'):
                    final.finish_generated_guitar({'arrangements':{'guitar':{'notes':[]}}}, tmp, tmp)
                self.assertEqual(prepare.call_args.kwargs['accompaniment_policy_version'],'3.12')

    def test_status_is_authoritative(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            target = workspace/'requested'/'desktop_export.json'
            def worker_process(args, **kw):
                state = Path(args[-1]).with_suffix('.status.json')
                new.save(state, dict(state='complete', message='已完成', result=dict(staged_v3=str(target))))
                return SimpleNamespace(returncode=0)
            with patch.object(new.subprocess, 'run', worker_process):
                result = new.run_worker(workspace, {}, workspace)
            self.assertEqual(result['staged_v3'], str(target))
            with self.assertRaisesRegex(ValueError, '本次暂存'):
                new.load_stage(workspace, workspace/'different', result)

    def test_isolated_piano_checks(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            piano = base/'piano'
            with patch.dict(os.environ, MUSICXML_XSD_DIR=str(base)):
                with self.assertRaisesRegex(FileNotFoundError, 'musicxml.xsd'):
                    new.prepare_schemas(base, piano)
                for name in new.XSD_NAMES:
                    (base/name).write_bytes(name.encode())
                new.prepare_schemas(base, piano)
                self.assertEqual(tree(piano/'xsd'), {Path(n):file_digest(base/n) for n in new.XSD_NAMES})
            module = Mock()
            with patch.dict('sys.modules', piano_v2_delivery=module), patch.object(new.sys, 'path', new.sys.path.copy()):
                new._engrave()
            release = Path('release').resolve()
            self.assertEqual(module.mock_calls, [
                call.build(Path('piano.json.gz'), release=release),
                call.verify(Path('out/piano')),
                call.recheck_attacks(Path('out/piano'), release=release)])

    def test_binding_verification_and_paths(self):
        binding = new.read(REFERENCE/'binding.json')
        self.assertEqual(delivery.validate_release_bundle(REFERENCE, SILVER, binding['outputs']), binding)
        for role in ('guitar_midi', 'vocal_pdf', 'piano_audio', '.mxl', '.musicxml'):
            with self.assertRaises(ValueError):
                delivery.validate_release_bundle(REFERENCE, SILVER, dict(binding['outputs'], **{role:'f'*64}))
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp).resolve()
            for name in ('other/task/release_v33', '可编辑工程/别的歌/task/release_v33',
                         '可编辑工程/'+SONG+'/../release_v33', '可编辑工程/'+SONG+'/a/b/release_v33'):
                with self.assertRaises(ValueError):
                    delivery.release_target(workspace, SONG, workspace/name)
            with self.assertRaisesRegex(ValueError, '服务器'):
                new.pull_bundle(workspace, '-oBad', '/example', SONG)
            task = workspace/'可编辑工程'/SONG/'bad_task'
            task.parent.mkdir(parents=True)
            task.touch()
            with self.assertRaisesRegex(ValueError, '上级'):
                delivery.release_target(workspace, SONG, task/'release_v33')


def mirror(workspace):
    """Use real v2 bytes even if the live catalogue has already grown past 24."""
    prior = historical_snapshot()
    published = workspace/'主机回传'
    for item in [*prior['files'], *follow_assets(prior['follow'])]:
        dest = published/item['path']
        dest.parent.mkdir(exist_ok=True, parents=True)
        shutil.copyfile(LIVE/item['path'], dest)
    (published/'.lock').write_bytes(b'0')
    with TemporaryDirectory(dir=workspace) as tmp:
        for src, dst in delivery.stage_indexes(Path(tmp), workspace, published, prior):
            src.replace(dst)
    return prior


def addition(workspace, work, song, *, vbr=False):
    """Rebind a copy of the same performance to a test name and the current four tracks."""
    stage_dir = work/'stages'/'selected'
    task = workspace/'可编辑工程'/song/'task_01'
    shutil.copytree(REFERENCE/'score', task/'score')
    shutil.copytree(REFERENCE/'prepared', stage_dir/'prepared')
    project = task/'score/project.json'
    result = dict(title=song, project_path=str(project), task_path=str(task/'task.json'),
                  staged_v3=str(stage_dir/'desktop_export.json'))
    new.save(stage_dir/'曲谱信息.json', dict(title=song, source_project=str(project), task_path=result['task_path']))
    live = new.read(LIVE/'全部乐谱.download.json')
    items = {f['role']:f for f in live['files'] if f['song'] == SILVER}
    meta = dict(passed=True, full_recording=True, source=str(project), source_sha256=file_digest(project),
                playback_dynamics_version='2', performance_sha256=file_digest(stage_dir/'prepared/project.json'),
                route_sha256=file_digest(stage_dir/'prepared/guitar/repeat_plan.json'),
                guitar=dict(pages=items['guitar_pdf']['pages']), vocal=dict(pages=items['vocal_pdf']['pages']),
                files=[], follow_hashes={})
    piano = work/'piano'
    out = piano/'out/piano'
    out.mkdir(parents=True)
    report = dict(pages=items['piano_pdf']['pages'], files={})
    for role, f in items.items():
        if role in new.PIANO_ROLES:
            ext = new.PIANO_ROLES[role]
            shutil.copyfile(LIVE/f['path'], out/('钢琴弹唱谱'+ext))
            report['files'][ext] = dict(sha256=f['sha256'])
        else:
            key = 'mix_audio' if role == 'original_audio' else role
            dest = stage_dir/delivery_filename(song, key)
            shutil.copyfile(LIVE/f['path'], dest)
            meta['files'].append(dict(role=key, path=dest.name, sha256=f['sha256']))
    for ext, path in new.archives(ROOT, SILVER).items():
        shutil.copyfile(path, out/('钢琴弹唱谱'+ext))
        report['files'][ext] = dict(sha256=file_digest(path))
    for part in ('guitar', 'vocal', 'piano'):
        name = 'follow_'+part+'.json'
        raw = (out if part == 'piano' else stage_dir)/name
        new.save(raw, [part])
        if part != 'piano':
            meta['follow_hashes'][name] = file_digest(raw)
    new.save(stage_dir/'desktop_export.json', meta)
    stage = new.load_stage(workspace, stage_dir.parent, result)
    if vbr:
        # Deliberately re-sign every downstream reference so only CBR checks can catch it.
        path = stage.paths['mix_audio']
        samples, rate = sf.read(path, dtype='float32')
        sf.write(path, samples, rate, bitrate_mode='VARIABLE')
        next(f for f in stage.meta['files'] if f['role']=='mix_audio')['sha256'] = file_digest(path)
    source, scores, hashes, pages = new.products(stage, piano, report)
    packet = json.loads(gzip.decompress((REFERENCE/'piano.json.gz').read_bytes()))
    binding = packet['binding']
    for role, rec in binding['tracks'].items():
        rec.update(name=stage.paths[role].name, sha256=file_digest(stage.paths[role]))
    binding['midi_sha256'] = hashes['guitar_midi']
    packet.update(song=song, tracks=binding['tracks'])
    packet['arrangement'].update(song=song, binding=binding)
    packet['arrangement_sha256'] = sha256(encoded(packet['arrangement'])).hexdigest()
    (piano/'piano.json.gz').write_bytes(gzip.compress(encoded(packet), mtime=0))

    def use_printed_part(s, part, directory, replay, *, exact):
        pdf, = replay.glob('*.pdf')
        name = f'follow_{part}.json'
        if not exact or new.read(replay/name) != [part] or file_digest(pdf) != hashes[part+'_pdf']:
            raise AssertionError('跟谱输入并非同一次实印')
        shutil.copytree(LIVE/'跟谱'/follow_id(SILVER)/part, directory)
        data = new.read(directory/name)
        data.update(song_id=s.song_id, clock=s.timing)
        new.save(directory/name, data)

    with patch('score_follow_render.export_part', use_printed_part):
        follow = new.build_follow(work, stage, source)
    bundle = new.build_release(stage, piano, hashes, work/'release_v33')
    return stage, source, scores, hashes, pages, follow, bundle


class Publication(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.workspace = Path(tmp.name).resolve()
        self.root = self.workspace/'主机回传'
        self.manifest = self.root/SNAPSHOT
        self.prior = mirror(self.workspace)
        self.assertEqual((self.prior['songs'], len(self.prior['files'])), (24, 240))
        self.assertEqual(self.prior['guitar_audio_revisions']['version'], 2)
        self.assertEqual(self.prior['follow']['version'], 1)

    def test_two_appends_and_pull(self):
        ledger = encoded(self.prior['guitar_audio_revisions'])
        prior = self.prior
        for count, title in [(25, SONG), (26, '测试歌手 - 第二首')]:
            params = addition(self.workspace, self.workspace/str(count), title)
            stage, source, scores, hashes, pages, follow, bundle = params
            if count == 25:
                current = new.commit_song(self.workspace, *params)
            else:
                current = delivery.publish_new_v3(self.workspace, title, source.paths, scores, hashes, pages,
                           file_digest(self.manifest), follow_stage=follow, binding_stage=bundle)
            self.assertEqual(current, new.read(self.manifest))
            self.assertEqual((current['songs'],len(current['files'])), (count,count*10))
            self.assertEqual(current['files'][:-10], prior['files'])
            self.assertEqual(current['follow']['songs'][:-1], prior['follow']['songs'])
            self.assertEqual(encoded(current['guitar_audio_revisions']), ledger)
            self.assertEqual(current['editors'], prior['editors'])
            bound, printed = _release(stage.target.parents[1], title, source.files)
            self.assertEqual(bound, stage.target)
            self.assertEqual(printed['tracks']['mix_audio']['sha256'], hashes['original_audio'])
            self.assertNotIn('desktop_exports', (bound/'prepared/verification.json').read_text('utf8'))
            self.assertEqual(historical_snapshot(self.root), self.prior)
            prior = current
        self.assertEqual(len(list((self.workspace/'可编辑工程').glob('*/*/release_v33/binding.json'))), 2)
        self.check_pull()

    def check_pull(self):
        client = self.workspace/'client'
        received = client/RECEIVED
        # Both sides of this transport fixture are disposable. Never link to LIVE.
        shutil.copytree(self.root, received, copy_function=os.link)
        archive = self.workspace/'test.zip'
        digest = file_digest(self.manifest)
        new.send_bundle(self.workspace, SONG, digest, archive)
        with ZipFile(archive) as original, ZipFile(self.workspace/'bad.zip','w') as bad:
            for name in original.namelist():
                bad.writestr(name, b'corrupt' if name=='piano.mxl' else original.read(name))
        with self.assertRaises(ValueError):
            new.install_bundle(client, SONG, digest, self.workspace/'bad.zip')
        self.assertFalse((client/'钢琴工程归档').exists())
        with patch.object(new, 'verify_source', side_effect=ValueError('readback')), self.assertRaisesRegex(ValueError, 'readback'):
            new.install_bundle(client, SONG, digest, archive)
        self.assertFalse((client/'可编辑工程').exists())
        self.assertFalse((client/'钢琴工程归档').exists())
        target = new.install_bundle(client, SONG, digest, archive)
        self.assertEqual(tree(target), tree(self.workspace/target.relative_to(client)))
        self.assertEqual(tree(client/'钢琴工程归档'/SONG), tree(self.workspace/'钢琴工程归档'/SONG))

    def test_rollback_before_manifest_and_read_only_preview(self):
        stage, source, scores, hashes, pages, follow, bundle = addition(self.workspace, self.workspace/'work', SONG)
        args = self.workspace, SONG, source.paths, scores, hashes, pages, file_digest(self.manifest)
        options = dict(binding_stage=bundle, follow_stage=follow)
        before = tree(self.workspace)
        with patch.object(delivery, 'delivery_lock', side_effect=AssertionError), \
                patch.object(delivery, 'TemporaryDirectory', side_effect=AssertionError):
            delivery.publish_new_v3(*args, **options, dry_run=True)
        self.assertEqual(tree(self.workspace), before)
        move = os.replace
        def fail(src, dest):
            if Path(dest) == self.manifest:
                self.assertTrue((stage.target/'binding.json').is_file())
                self.assertTrue((self.root/'跟谱'/source.song_id/'试听.html').is_file())
                raise OSError('before manifest')
            move(src, dest)
        with patch.object(os, 'replace', fail), self.assertRaisesRegex(OSError,'before manifest'):
            delivery.publish_new_v3(*args, **options)
        self.assertEqual(tree(self.workspace), before)
        for path in [stage.target, self.root/'乐谱'/SONG, self.root/'跟谱'/source.song_id,
                     self.workspace/'钢琴工程归档'/SONG]:
            self.assertFalse(path.exists(), path)
        self.assertFalse(list((self.workspace/'可编辑工程').rglob('binding.json')))
        stage.target.mkdir()
        with self.assertRaisesRegex(ValueError, '已存在'):
            delivery.publish_new_v3(*args, **options, dry_run=True)

    def test_reject_new_vbr_and_roll_back_readback(self):
        params = addition(self.workspace, self.workspace/'work', SONG, vbr=True)
        before = tree(self.workspace)
        with self.assertRaisesRegex(ValueError, '码率|Info'):
            new.commit_song(self.workspace, *params)
        self.assertEqual(tree(self.workspace), before)
        self.assertFalse(params[0].target.exists())


if __name__ == '__main__':
    unittest.main()
