"""End-to-end publication in a disposable mirror, including native PowerShell."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from urllib.parse import quote

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT=Path(__file__).resolve().parents[2]
sys.path.insert(0,str(ROOT/'程序/desktop'))
from returned_catalogue import (SNAPSHOT,V3_SUFFIXES,delivery_filename,follow_id,validate_snapshot,
                                render_library,RETURN_PREFIX,file_digest,follow_assets)
from pdf_delivery import publish_follow_library,publish_new_v3,refresh_player,publish
from score_follow_build import write_song,read_parts,entry_metadata
from platform_runtime import CHROME
import publish_local_right_hand as local

PW=Path('C:/Program Files/PowerShell/7/pwsh.exe')
SCRIPT=ROOT/'接收乐谱.ps1'
PARTS=('guitar','piano','vocal')


def tree(root):
    return {p.relative_to(root):file_digest(p) for p in root.rglob('*') if p.is_file()}


def make_song(root,song):
    folder=root/'乐谱'/song
    folder.mkdir(parents=True)
    paths={}
    for role in V3_SUFFIXES:
        p=paths[role]=folder/delivery_filename(song,role)
        p.write_bytes(b'%PDF-'+role.encode()+song.encode())
    return paths


def package(stage,song,paths):
    code=follow_id(song)
    d=stage/code
    clock=dict(total_frames=44100,sample_rate=44100,audio_origin_seconds=0,score_end_seconds=1,
               duration_seconds=1,full_recording=True,sections=[],chords=[])
    for part in PARTS:
        folder=d/part
        folder.mkdir(parents=True)
        page=folder/'page.webp'
        Image.new('RGB',(30,40),'white').save(page,'WEBP',lossless=True)
        h=file_digest(page)
        name='p001-'+h[:8]+'.webp'
        page.rename(folder/name)
        visit=dict(page=1,start_sec=0,end_sec=1,start_tick=0,end_tick=480,pass_index=1,total_passes=1,
                   measure_bbox=[0,0,1,1],display_measure=1,play_measure=1,visit_index=0,
                   vocal_bbox=[0,.2,1,.7],anchors=[[0,0],[480,1]],note_hits=[])
        data=dict(song_id=code,part=part,schema_version=1,pdf_sha256=file_digest(paths[part+'_pdf']),
                  pages=[dict(image=name,page=1,width_px=30,height_px=40,sha256=h)],clock=clock,visits=[visit])
        (folder/f'follow_{part}.json').write_text(json.dumps(data))
    meta=dict(song_id=code,title=song,artist='',key='C',capo=0,bpm=100,
              files={k:dict(path=song+'/'+p.name,sha256=file_digest(p)) for k,p in paths.items()})
    write_song(d,meta)
    return d


class Delivery(unittest.TestCase):
    def setUp(self):
        tmp=TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base=Path(tmp.name).resolve()
        self.server=self.base/'主机回传'
        self.client=self.base/'client'
        self.client.mkdir()
        self.received=self.client/'成品乐谱/服务器回传'
        self.stage=self.base/'跟谱'
        self.song='乐队 - 试曲'
        self.files=make_song(self.server,self.song)
        self.old=render_library(self.server/'乐谱',{self.song:self.files},
            reported={p:1 for p in self.files.values()},editors={self.song:'abcde01234567890'})
        self.manifest=self.server/SNAPSHOT
        (self.server/'.lock').write_bytes(b'0')
        self.manifest.write_bytes(json.dumps(self.old).encode())
        self.folder=package(self.stage,self.song,self.files)

    def install(self,**opts):
        return publish_follow_library(self.base,self.stage,file_digest(self.manifest),**opts)

    def receive(self,offline=False,ok=True):
        p=subprocess.run([str(PW),'-NoProfile','-File',str(SCRIPT),'-Workspace',str(self.client),
                          *(['-CompleteOnly'] if offline else ['-FromDirectory',str(self.server)])],
                         capture_output=True,text=True,encoding='utf8',timeout=60)
        self.assertEqual(p.returncode==0,ok,p.stdout+p.stderr)
        return p.stdout

    def test_contract_and_refresh(self):
        before=tree(self.server)
        snap=self.install(dry_run=True)
        self.assertEqual(before,tree(self.server))
        self.assertEqual(snap,self.install())
        self.assertEqual(self.old['files'],snap['files'])
        self.assertEqual(self.old['editors'],snap['editors'])
        h=file_digest(self.manifest)
        self.assertEqual(refresh_player(self.base,h),h)
        self.assertEqual(publish(self.base,self.song,self.server/'乐谱'/self.song,self.files,
                         page_counts={p:1 for p in self.files.values()})['follow'],snap['follow'])
        with self.assertRaises(ValueError):
            publish_follow_library(self.base,self.stage,'0'*64)
        for edit in (lambda f:f.update(version=3),lambda f:f['songs'].clear(),
                     lambda f:f['runtime'].append(f['runtime'][0]),
                     lambda f:f['runtime'][0].update(sha256='z'*64),
                     lambda f:f['songs'][0].update(entry='../x'),
                     lambda f:f['songs'][0]['parts']['guitar'].update(pdf_sha256='0'*64),
                     lambda f:f['songs'][0]['parts']['piano']['images'][0].update(path='跟谱/../x')):
            bad=deepcopy(snap)
            edit(bad['follow'])
            with self.assertRaises(ValueError): validate_snapshot(bad)
        for field in ('html','library_html','history_html'):
            url=quote((RETURN_PREFIX if field=='html' else '')+snap['follow']['songs'][0]['entry'])
            self.assertEqual(snap[field].count('data-follow="'+url+'"'),1)
            bad=deepcopy(snap)
            bad[field]=bad[field].replace(url,'bad')
            bad[field.removesuffix('_html')+'_sha256']=sha256(bad[field].encode()).hexdigest()
            with self.assertRaises(ValueError): validate_snapshot(bad)

    def test_rollback_append(self):
        # Use a full-size synthetic cohort so that reordering or losing a
        # historical binding cannot be hidden by a single-song test.
        entries={self.song:self.files}
        for index in range(1,24):
            song=f'测试歌手 - 曲目 {index}'
            entries[song]=make_song(self.server,song)
            package(self.stage,song,entries[song])
        snapshot=render_library(self.server/'乐谱',entries,editors=self.old['editors'],
                                reported={p:1 for group in entries.values() for p in group.values()})
        self.manifest.write_bytes(json.dumps(snapshot).encode())
        old=self.install()
        self.assertEqual(len(old['files']),240)
        before=tree(self.server)
        (self.stage/'runtime/player.css').write_bytes(b'new css')
        move=os.replace
        def fail(src,dst):
            if Path(dst)==self.manifest: raise OSError('manifest')
            move(src,dst)
        with patch('os.replace',side_effect=fail),self.assertRaises(OSError):
            self.install()
        self.assertEqual(before,tree(self.server))
        song='另一个歌手 - 新歌'
        files=make_song(self.base/'export',song)
        package(self.stage,song,files)
        scores={k:self.base/('test'+k) for k in ('.musicxml','.mxl')}
        for f in scores.values(): f.write_bytes(b'xml')
        args=self.base,song,files,scores,{k:file_digest(f) for k,f in {**files,**scores}.items()},{
            k:1 for k in files if k.endswith('_pdf')},file_digest(self.manifest)
        with self.assertRaises(ValueError): publish_new_v3(*args)
        with patch('os.replace',side_effect=fail),self.assertRaises(OSError):
            publish_new_v3(*args,follow_stage=self.stage)
        self.assertEqual(before,tree(self.server))
        self.assertFalse((self.server/'跟谱'/follow_id(song)).exists())
        result=publish_new_v3(*args,follow_stage=self.stage)
        self.assertEqual(result['follow']['songs'][:-1],old['follow']['songs'])
        self.assertEqual(result['files'][:240],old['files'])
        self.assertEqual(result['songs'],25)
        self.receive()
        self.receive(True)

    def test_receiver_tamper_rollback(self):
        self.assertEqual(SCRIPT.read_bytes(),(ROOT/'maintained/接收乐谱.ps1').read_bytes())
        snapshot=self.install()
        self.receive()
        self.receive(True)
        self.assertIn('下载 0 件',self.receive())
        for item in follow_assets(snapshot['follow']):
            p=self.received/item['path']
            original=p.read_bytes()
            p.write_bytes(b'bad')
            self.receive(True,False)
            p.write_bytes(original)
        before=tree(self.client)
        asset=self.server/snapshot['follow']['runtime'][0]['path']
        latest=asset.read_bytes()
        asset.write_bytes(b'bad')
        (self.received/snapshot['follow']['runtime'][0]['path']).unlink()
        self.receive(ok=False)
        asset.write_bytes(latest)
        (self.received/snapshot['follow']['runtime'][0]['path']).write_bytes(latest)
        self.assertEqual(before,tree(self.client))
        (self.stage/'runtime/player.css').write_bytes(b'new')
        self.install()
        import ctypes
        from ctypes import wintypes
        create=ctypes.WinDLL('kernel32',use_last_error=True).CreateFileW
        create.restype=wintypes.HANDLE
        handle=create(str(self.client/'全部乐谱.html'),0x80000000,1,None,3,0,None)
        self.assertNotEqual(handle,ctypes.c_void_p(-1).value)
        try:self.receive(ok=False)
        finally:ctypes.windll.kernel32.CloseHandle(wintypes.HANDLE(handle))
        self.assertEqual(before,tree(self.client))
        self.assertFalse(list(self.received.glob('.接收-*')))

    def test_malformed_snapshot_never_installs(self):
        snapshot=self.install()
        self.receive()
        before=tree(self.client)
        for change in ('path','duplicate','entry','pdf','runtime'):
            candidate=deepcopy(snapshot)
            f=candidate['follow']
            part=f['songs'][0]['parts']['guitar']
            if change=='path':
                part['data']='跟谱/../外部文件'
            elif change=='duplicate':
                f['songs'].append(f['songs'][0])
            elif change=='pdf':
                part['pdf_sha256']='0'*64
            elif change=='runtime':
                f['runtime'][0]['bytes']+=1
            else:
                candidate['history_html']=candidate['history_html'].replace('data-follow="','data-follow="wrong')
                candidate['history_sha256']=sha256(candidate['history_html'].encode()).hexdigest()
            self.manifest.write_bytes(json.dumps(candidate).encode())
            self.receive(ok=False)
            self.assertEqual(before,tree(self.client))

    def test_unbound_assets_fail_publication(self):
        before=tree(self.server)
        for p in [self.folder/'试听.html',next(self.folder.glob('vocal/*.webp')),
                  self.folder/'piano/follow_piano.json']:
            original=p.read_bytes()
            p.write_bytes(b'bad')
            with self.assertRaises(ValueError):
                self.install()
            self.assertEqual(before,tree(self.server))
            p.write_bytes(original)

    def test_three_pages(self):
        row=self.install()['follow']['songs'][0]
        self.receive()
        with sync_playwright() as pw:
            browser=pw.chromium.launch(executable_path=CHROME,headless=True)
            for path in (self.client/'全部乐谱.html',self.received/'全部乐谱.html',self.received/'查阅.html'):
                p=browser.new_page()
                p.add_init_script("window.starts=0;HTMLMediaElement.prototype.play=function(){starts++;return Promise.resolve()}")
                p.goto(path.as_uri())
                with p.context.expect_page(timeout=5000) as opened:
                    p.locator('button[data-guitar-audio]').click()
                tab=opened.value
                tab.wait_for_load_state()
                from urllib.parse import unquote
                self.assertEqual(unquote(tab.url),unquote((self.received/row['entry']).as_uri()))
                self.assertEqual(p.evaluate('window.starts'),0)
                tab.close()
                p.close()
            browser.close()


    def test_real_local_override_and_merge(self):
        from types import SimpleNamespace
        from score_follow_sources import iter_sources
        from score_follow_render import RUNTIME,replay
        from score_follow_build import song_metadata
        from right_hand_delivery import deliver
        self.song='孙燕姿 - 银泰'
        binding, = (ROOT/'可编辑工程'/self.song).glob('*/release_v33/binding.json')
        self.assertEqual(json.loads(binding.read_bytes())['song'], self.song)
        s=next(iter_sources(songs=[self.song]))
        self.assertTrue(s.timing['full_recording'])
        self.files=make_song(self.server,self.song)
        for k,path in self.files.items():
            shutil.copyfile(s.paths[k],path)
        fixture=render_library(self.server/'乐谱',{self.song:self.files},reported={p:1 for p in self.files.values()})
        self.manifest.write_bytes(json.dumps(fixture).encode())
        d=package(self.stage,self.song,self.files)
        meta=song_metadata(s)
        for part in PARTS:
            f=d/part/f'follow_{part}.json'
            data=json.loads(f.read_bytes())
            data['clock']=s.timing
            f.write_bytes(json.dumps(data).encode())
        write_song(d,meta)
        row=self.install()['follow']['songs'][0]
        self.receive()
        folder=self.received/'乐谱'/self.song
        entry=self.received/row['entry']
        marker=(folder/self.files['guitar_pdf'].name).with_suffix('.本机选法.json')
        with TemporaryDirectory(dir=RUNTIME) as tmp:
            trial=replay(s,'guitar',Path(tmp))
            files=self.base/'job/files'
            files.mkdir(parents=True)
            pdf=next(trial.glob('*.pdf'))
            coords=trial/'follow_guitar.json'
            for p in (pdf,coords):
                shutil.copyfile(p,files/p.name)
            pdf=files/pdf.name
            project=s.prepared/'project.json'
            job=dict(status='complete',explicit_delivery=True,pages=json.loads((trial/'verification.json').read_bytes())['pages'],
                     source=str(project),source_hashes={str(project):file_digest(project)},
                     performance_project=str(project),performance_sha256=file_digest(project),
                     performance_route_sha256=file_digest(project.parent/'guitar/repeat_plan.json'),
                     outputs=dict(pdf=pdf.name,follow=coords.name),
                     output_hashes={p.name:file_digest(p) for p in files.iterdir()})
            editor=SimpleNamespace(print_queue=SimpleNamespace(get=lambda *a:job,file=lambda *a:pdf),
                                   print_source=lambda b:project,load=lambda i:{'project':{}})
            body=dict(format='pdf',job_id='print',project_id='one')
            old=tree(self.received)
            def apply():
                with patch('right_hand_delivery.destination',return_value=(folder,True)):
                    return deliver(editor,self.client/'程序',body)
            unlink=Path.unlink
            def fail_retire(path,*a,**kw):
                if path==self.received/row['parts']['guitar']['images'][0]['path']:
                    raise OSError('retire')
                return unlink(path,*a,**kw)
            with patch.object(Path,'unlink',fail_retire):
                with self.assertRaisesRegex(OSError,'retire'):
                    apply()
            self.assertEqual(old,tree(self.received))
            self.assertEqual(set(apply()['paths']),{'pdf','audio','midi'})
            saved=json.loads(marker.read_bytes())
            self.assertEqual(set(saved['server_sha256']),set(local.GUITAR_SUFFIXES))
            self.assertEqual(set(saved['local_sha256']),set(local.GUITAR_SUFFIXES))
            self.assertEqual(saved['follow']['guitar']['pdf_sha256'],file_digest(pdf))
            self.receive(True)
            before=tree(self.received)
            import soundfile as sf
            import numpy as np
            bad=files/'short.mp3'
            sf.write(bad,np.zeros((44100,2)),44100)
            with self.assertRaisesRegex(ValueError,'五轨'):
                local.publish_pdf(self.client,self.song,pdf,
                                  dict(guitar_audio=bad,guitar_midi=s.paths['guitar_midi']),job=job)
            self.assertEqual(before,tree(self.received))
            with self.assertRaisesRegex(ValueError,'单人声已换版'):
                local.publish_pdf(self.client,self.song,pdf,{},job=dict(job,mastering_vocals_sha256='0'*64))
            self.assertEqual(before,tree(self.received))
            (files/coords.name).write_bytes(b'tampered')
            with self.assertRaisesRegex(ValueError,'实印跟谱'):
                apply()
            self.assertEqual(before,tree(self.received))
        for part in ('piano','vocal'):
            f=d/part/f'follow_{part}.json'
            data=json.loads(f.read_bytes())
            data['revision']=2
            f.write_bytes(json.dumps(data).encode())
        write_song(d,meta)
        (self.stage/'runtime/player.css').write_bytes(b'/* new */')
        self.install()
        self.receive()
        self.receive(True)
        after=json.loads(marker.read_bytes())
        self.assertEqual(after['local_sha256'],saved['local_sha256'])
        self.assertEqual(after['follow']['guitar'],saved['follow']['guitar'])
        self.assertNotEqual(after['follow']['entry_sha256'],saved['follow']['entry_sha256'])
        self.assertEqual(entry_metadata(entry)['files']['guitar_pdf']['sha256'],saved['local_sha256']['guitar_pdf'])
        self.assertIn('"revision":2',entry.read_text(encoding='utf8'))
        self.assertEqual((self.received/'跟谱/runtime/player.css').read_bytes(),b'/* new */')
        self.assertIn('下载 0 件',self.receive())
        # Recomposition is required even when only the runtime or only the entry changes.
        for runtime_only in (True,False):
            if runtime_only:
                (self.stage/'runtime/player.css').write_bytes(b'/* runtime only */')
            else:
                meta['title'] += ' test'
                write_song(d,meta)
                (self.stage/'runtime/player.css').write_bytes(b'/* runtime only */')
            self.install()
            stamp = marker.stat().st_mtime_ns
            self.receive()
            self.receive(True)
            self.assertGreater(marker.stat().st_mtime_ns,stamp)
            rebound = json.loads(marker.read_bytes())
            self.assertEqual(file_digest(entry),rebound['follow']['entry_sha256'])
            self.assertEqual(entry_metadata(entry)['title'],meta['title'])
            self.assertEqual(rebound['local_sha256'],saved['local_sha256'])
        # Sound updates preserve the local print and rebind the server hashes.
        export=self.base/'new'
        shutil.copytree(self.files['guitar_pdf'].parent,export)
        changed={k:export/v.name for k,v in self.files.items()}
        changed['guitar_midi'].write_bytes(b'updated')
        meta['files']['guitar_midi']['sha256']=file_digest(changed['guitar_midi'])
        import score_audio_delivery as audio
        for i,k in enumerate(('guitar_audio','original_audio','vocals_audio','accompaniment_audio')):
            audio.write_mp3(changed[k],np.full((44100,2),.1*(i+1)))
            meta['files'][k]['sha256']=file_digest(changed[k])
        write_song(d,meta)
        (self.stage/'runtime/player.css').write_bytes(b'/* runtime only */')
        snap=publish(self.base,self.song,export,changed,page_counts={p:1 for p in changed.values()},follow_stage=self.stage)
        (self.stage/'runtime/player.css').write_bytes(b'/* combined */')
        self.install()
        self.receive()
        self.receive(True)
        rebound=json.loads(marker.read_bytes())
        self.assertEqual(rebound['local_sha256'],saved['local_sha256'])
        self.assertEqual(rebound['server_sha256']['guitar_midi'],file_digest(changed['guitar_midi']))
        self.assertEqual(file_digest(entry),rebound['follow']['entry_sha256'])
        for role,digest in saved['local_sha256'].items():
            self.assertEqual(file_digest(folder/self.files[role].name),digest)
            self.assertEqual(entry_metadata(entry)['files'][role]['sha256'],digest)
        self.assertEqual(rebound['server_sha256']['guitar_audio'],file_digest(changed['guitar_audio']))
        self.assertEqual((self.received/'跟谱/runtime/player.css').read_bytes(),b'/* combined */')
        for k in ('original_audio','vocals_audio','accompaniment_audio'):
            self.assertEqual(file_digest(folder/changed[k].name),file_digest(changed[k]))
            self.assertEqual(entry_metadata(entry)['files'][k]['sha256'],file_digest(changed[k]))
        for item in saved['follow']['guitar']['images']:
            self.assertEqual(file_digest(self.received/item['path']),item['sha256'])
        marker.write_bytes(b'{broken')
        self.receive(True,ok=False)
        self.receive()
        self.receive(True)
        self.assertFalse(marker.exists())
        for k in local.GUITAR_SUFFIXES:
            self.assertEqual(file_digest(folder/changed[k].name),file_digest(changed[k]))


if __name__=='__main__':
    unittest.main()
