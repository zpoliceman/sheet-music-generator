"""Transactions, legacy catalogue compatibility, and the real PowerShell receiver."""
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT/'程序/desktop'))
from returned_catalogue import (BY_VERSION, ROLE_SUFFIXES, SNAPSHOT, delivery_filename,
                                file_digest, render_library, validate_snapshot)
from pdf_delivery import publish_piano_library, refresh_player
from publish_local_right_hand import GUITAR_SUFFIXES, publish_pdf

PWSH = Path(r'C:\Program Files\PowerShell\7\pwsh.exe')


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name).resolve()
        self.root=self.base/'主机回传'
        self.client=self.base/'client'
        self.returned=self.client/'成品乐谱/服务器回传'
        self.client.mkdir()
        (self.base/'可编辑工程').mkdir()
        self.library=self.root/'乐谱'
        self.song='歌手 - 测试'
        self.entries={}
        self.additions={}
        self.pages={}
        for i,song in enumerate((self.song,'另一首 (Live)')):
            folder=self.library/song
            folder.mkdir(parents=True)
            files={}
            for role in ROLE_SUFFIXES:
                p=folder/delivery_filename(song,role)
                p.write_bytes((role+song).encode())
                files[role]=p
                if role.endswith('_pdf'):
                    self.pages[p]=3
            self.entries[song]=files
            piano=self.base/str(i)
            piano.mkdir()
            records={}
            for ext in ('.mid','.pdf','.mp3','.musicxml','.mxl'):
                p=piano/('钢琴弹唱谱'+ext)
                p.write_bytes((song+ext).encode())
                records[ext]={'sha256':file_digest(p)}
            self.additions[song]=(piano,dict(song=song,pages=5,files=records))
        self.v2=render_library(self.library,self.entries,reported=self.pages)
        self.write(self.v2)
        self.before=file_digest(self.root/SNAPSHOT)

    def write(self,snapshot):
        (self.root/SNAPSHOT).write_text(json.dumps(snapshot,ensure_ascii=False),encoding='utf8')

    def install(self, preview=False):
        return publish_piano_library(self.base,self.additions,{self.song:'0123456789abcdef'},
                                     self.before,dry_run=preview)

    def test_v1_v2_v3(self):
        v1=render_library(self.library,{song:{r:f[r] for r in BY_VERSION[1]}
                          for song,f in self.entries.items()},reported=self.pages)
        for f in v1['files']:
            f.pop('song')
            f.pop('role')
        for version,snap in enumerate([v1,self.v2,self.install(True)],1):
            validate_snapshot(snap)
            self.assertEqual(snap['version'],version)
            self.assertEqual(len(snap['files']),2*len(BY_VERSION[version]))
        self.assertEqual(file_digest(self.root/SNAPSHOT),self.before)

    def test_links_and_tracks(self):
        snap=self.install()
        for field in ('html','library_html','history_html'):
            html=snap[field]
            self.assertEqual(html.count('class="editor"'),1)
            for item in snap['files']:
                self.assertIn(quote(item['path']),html)
            for key in ('piano','guitar','mix','acc','vocals'):
                self.assertEqual(html.count('data-'+key+'-audio="'),2)
                self.assertEqual(html.count('data-volume="'+key+'"'),1)
            for caption in ('纯钢琴','钢琴＋人声','纯吉他','吉他＋人声','原唱','单人声','原曲伴奏','钢琴谱','钢琴 MIDI','吉他 MIDI'):
                self.assertIn(caption,html)
        self.assertEqual(len(list((self.base/'钢琴工程归档').rglob('*.mxl'))),2)
        self.assertEqual(len(list(self.library.rglob('*.mxl'))),0)
        self.assertEqual((self.root/'manifest.json').read_bytes(),(self.root/SNAPSHOT).read_bytes())

    def test_refresh_player_keeps_all_files(self):
        self.install()
        current=file_digest(self.root/SNAPSHOT)
        self.assertEqual(refresh_player(self.base,current),current)
        self.entries[self.song]['vocals_audio'].write_bytes(b'changed')
        with self.assertRaises(ValueError):
            refresh_player(self.base,current)
        self.assertEqual(file_digest(self.root/SNAPSHOT),current)

    def test_invalid_v3(self):
        good=self.install(True)
        for field,value in [('path','乐谱/../损坏.mp3'),('sha256','x'*64),('role','guitar_audio'),('pages',1)]:
            bad=deepcopy(good)
            bad['files'][-1][field]=value
            with self.assertRaises(ValueError):
                validate_snapshot(bad)
        for key in ['html','library_html','history_html','files','songs']:
            bad=deepcopy(good)
            bad.pop(key)
            with self.assertRaises(ValueError):
                validate_snapshot(bad)
        for key in ['piano_pdf','piano_audio','piano_midi']:
            bad=deepcopy(good)
            bad['files'].remove(next(f for f in bad['files'] if f['role']==key))
            with self.assertRaises(ValueError):
                validate_snapshot(bad)

    def test_rollback_and_stale_index(self):
        before={p:file_digest(p) for p in self.root.rglob('*') if p.is_file()}
        from os import replace
        def failure(src,dest):
            if dest==self.root/SNAPSHOT:
                raise OSError('模拟提交清单时出错')
            replace(src,dest)
        with patch('pdf_delivery.os.replace',side_effect=failure),self.assertRaises(OSError):
            self.install()
        self.assertEqual(before,{p:file_digest(p) for p in self.root.rglob('*') if p.is_file() and p.name!='.lock'})
        self.assertFalse((self.base/'钢琴工程归档').exists())
        self.write(dict(version=1))
        with self.assertRaises(ValueError):
            self.install()

    def receive(self,*args,ok=True):
        result=subprocess.run([str(PWSH),'-NoProfile','-File',str(ROOT/'maintained/接收乐谱.ps1'),
                               '-Workspace',str(self.client),'-FromDirectory',str(self.root),*args],
                              capture_output=True,text=True,encoding='utf-8',timeout=45)
        self.assertEqual(result.returncode==0,ok,result.stdout+result.stderr)
        return result.stdout

    def test_receiver_and_override(self):
        self.assertEqual((ROOT/'接收乐谱.ps1').read_bytes(),(ROOT/'maintained/接收乐谱.ps1').read_bytes())
        self.assertIn('下载 14 件',self.receive())
        good=self.install()
        self.assertIn('下载 6 件',self.receive())
        paths={r['path']:file_digest(self.returned/r['path']) for r in good['files']}
        for key in ('files','html','history_html'):
            bad=deepcopy(good)
            if key=='files':
                bad[key].pop()
            else:
                bad[key]+='非法变动'
            self.write(bad)
            self.receive(ok=False)
            self.assertEqual(paths,{p:file_digest(self.returned/p) for p in paths})
            self.assertEqual(good,json.loads((self.returned/'全部乐谱.download.json').read_bytes()))
        self.write(good)
        local={}
        for role in GUITAR_SUFFIXES:
            local[role]=self.base/role
            local[role].write_bytes(('changed'+role).encode())
        publish_pdf(self.client,self.song,local.pop('guitar_pdf'),local)
        self.assertIn('下载 0 件',self.receive())
        self.assertIn('离线核对通过，2 首、20 件。',self.receive('-CompleteOnly'))
        for f in good['files']:
            changed=f['song']==self.song and f['role'] in GUITAR_SUFFIXES
            self.assertEqual(file_digest(self.returned/f['path'])!=paths[f['path']],changed)
        broken=self.returned/next(r['path'] for r in good['files'] if r['role']=='piano_audio')
        broken.write_bytes(b'changed')
        self.receive('-CompleteOnly',ok=False)
        self.assertIn('下载 1 件',self.receive())
        self.receive('-CompleteOnly')


if __name__=='__main__':
    unittest.main()
