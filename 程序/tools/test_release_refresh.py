"""A disposable server and receiver exercise an append followed by two replacements."""
from pathlib import Path
import os
import shutil
import subprocess
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

from PIL import Image

from test_publish_new_song import SONG, addition, mirror, new, delivery, RECEIVED, SNAPSHOT, tree
from test_score_follow_delivery import PW, SCRIPT
from returned_catalogue import file_digest
from score_follow_build import write_song, song_metadata


class Refresh(unittest.TestCase):
    def test_refresh_request_preserves_explicit_policy(self):
        with TemporaryDirectory() as root:
            self.assertEqual(new.stage_request(dict(action='rearrange'), Path(root))['accompaniment_policy_version'],
                             '3.12')
            for version in ('3.3','3.4','3.5','3.6','3.7','3.8','3.9','3.10','3.11','3.12'):
                request = dict(action='generate',accompaniment_policy_version=version)
                staged = new.stage_request(request,Path(root))
                self.assertEqual(staged['accompaniment_policy_version'],version)
                self.assertEqual(staged['ymt3_policy'],'required')

    def test_replace_and_rollback(self):
        with TemporaryDirectory() as root:
            self.check(Path(root).resolve())

    def check(self, workspace):
        public = workspace / '主机回传'
        frozen = mirror(workspace)
        stage, source, scores, hashes, pages, follow, bundle = addition(workspace,workspace/'work',SONG)
        manifest = public/SNAPSHOT

        def publish(target, **options):
            return delivery.publish_new_v3(workspace, SONG, source.paths, scores, hashes, pages,
                file_digest(manifest),follow_stage=follow,binding_stage=(bundle[0],target),**options)

        # Both the standalone historical song and the editor-bound ones are in the ledger.
        for title in frozen['guitar_audio_revisions']['songs']:
            with self.assertRaisesRegex(ValueError, '历史'):
                delivery.require_refreshable(frozen,title)
        with self.assertRaisesRegex(ValueError,'历史'):
            delivery.require_refreshable(frozen,'孙燕姿 - 当冬夜渐暖')
        delivery.require_refreshable(frozen,'孙燕姿 - 当冬夜渐暖',first_install=True)
        delivery.require_refreshable(frozen,'孙燕姿 - 童谣1987')
        prior = publish(stage.target)
        client = workspace/'client'
        received = client/RECEIVED
        # The client keeps only the download manifest. Copying the server's
        # primary manifest would leave a stale second copy after a refresh.
        def receive():
            if os.name == 'nt':
                client.mkdir(exist_ok=True)
                result = subprocess.run([str(PW),'-NoProfile','-File',str(SCRIPT),'-Workspace',str(client),
                                         '-FromDirectory',str(public)], capture_output=True, text=True,
                                        encoding='utf8', timeout=300)
                self.assertEqual(result.returncode,0,result.stdout+result.stderr)
            else:
                shutil.copytree(public,received,dirs_exist_ok=True,ignore=shutil.ignore_patterns(SNAPSHOT,'manifest.json'))
            self.assertEqual(file_digest(received/'全部乐谱.download.json'),file_digest(manifest))
        receive()
        archive = workspace/'bundle.zip'
        def pull():
            digest = file_digest(manifest)
            new.send_bundle(workspace, SONG, digest, archive)
            return new.install_bundle(client, SONG, digest, archive)
        installed = pull()
        self.assertTrue(installed.is_dir())
        entry = follow/source.song_id
        meta = entry/'vocal/follow_vocal.json'
        data = new.read(meta)
        page = data['pages'][0]
        old_name = page['image']
        old = public/'跟谱'/source.song_id/'vocal'/old_name
        # Re-encode a real page losslessly, changing its content-addressed filename.
        with Image.open(meta.parent/old_name) as original:
            original.save(meta.parent/'fresh.webp',lossless=True,method=0)
        page['sha256'] = file_digest(meta.parent/'fresh.webp')
        page['image'] = 'p001-'+page['sha256'][:8]+'.webp'
        self.assertNotEqual(page['image'], old_name)
        (meta.parent/'fresh.webp').rename(meta.parent/page['image'])
        with source.paths['vocal_pdf'].open('ab') as f:
            f.write(b'\n')
        hashes['vocal_pdf'] = file_digest(source.paths['vocal_pdf'])
        data['pdf_sha256'] = source.files['vocal_pdf']['sha256'] = hashes['vocal_pdf']
        new.save(meta,data)
        write_song(entry,song_metadata(source))
        html = entry/'试听.html'
        html.write_bytes(new.new_entry_html(html.read_text('utf8')).encode())
        with scores['.musicxml'].open('ab') as f:
            f.write(b'\n')
        hashes['.musicxml'] = file_digest(scores['.musicxml'])
        binding = new.read(bundle[0]/'binding.json')
        new.save(bundle[0]/'binding.json',dict(binding,outputs=hashes))
        target = stage.target.parents[1]/'another_task'/'release_v33'
        before = tree(public)
        preview = publish(target,dry_run=True)
        self.assertEqual(tree(public),before)
        self.assertEqual(preview['songs'],25)
        self.assertEqual(preview['files'][:-10],frozen['files'])
        self.assertEqual(preview['follow']['songs'][:-1],frozen['follow']['songs'])
        self.assertEqual(preview['guitar_audio_revisions'],frozen['guitar_audio_revisions'])
        def fail():
            self.assertTrue(target.is_dir())
            self.assertFalse(stage.target.exists())
            self.assertFalse(old.exists())
            raise ValueError('rollback')
        with self.assertRaisesRegex(ValueError, 'rollback'):
            publish(target,verify=fail)
        self.assertEqual(tree(public),before)
        self.assertTrue(stage.target.is_dir())
        self.assertFalse(target.exists())
        current = new.commit_song(workspace, stage, source, scores, hashes, pages, follow, (bundle[0],target))
        self.assertEqual(preview,current)
        self.assertFalse(old.exists())
        self.assertTrue(old.with_name(page['image']).exists())
        self.assertFalse(stage.target.exists())
        self.assertEqual(publish(target),current)
        self.assertEqual(len(list(target.parents[1].glob('*/release_v33/binding.json'))),1)
        # Exercise the stock receiver, then the independent binding/score transfer.
        receive()
        if os.name == 'nt':
            self.assertFalse((received/old.relative_to(public)).exists())
        old_binding = tree(installed)
        with patch.object(new, 'verify_source',side_effect=ValueError('rollback')), self.assertRaisesRegex(ValueError,'rollback'):
            pull()
        self.assertEqual(tree(installed),old_binding)
        self.assertEqual(tree(pull()), tree(target))
        self.assertFalse(installed.exists())
        self.assertEqual(tree(client/'钢琴工程归档'/SONG),tree(workspace/'钢琴工程归档'/SONG))
        self.assertEqual(len([r for r in current['files'] if r['song']==SONG]),10)
        self.assertNotEqual(prior,current)

