"""Isolated publication against real catalogues. Synthetic audio never leaves the fixture."""
from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import json
import os
import shutil
import subprocess
import unittest

import numpy as np
import soundfile as sf

import rebuild_cbr_audio_library as rebuild
import guitar_audio_revisions as rev
import score_audio_delivery as audio
import pdf_delivery as delivery
from piano_v2_source import ROOT, RECEIVED, INSTALLED, _catalog
from score_follow_build import RUNTIME, read_parts, recompose_audio_revision
from score_follow_sources import iter_sources
from test_score_follow_delivery import SCRIPT, PW, tree, file_digest
from returned_catalogue import follow_assets, render_library

LIVE = ROOT/RECEIVED
ROLES = rev.AUDIO_ROLES_V2


def historical_snapshot(live=LIVE):
    """Only these 24 songs participated in the v1 -> v2 sound revision."""
    prior = json.loads((live/'全部乐谱.download.json').read_bytes())
    ledger = prior['guitar_audio_revisions']
    titles = ledger['songs'].keys()
    follow = dict(prior['follow'], songs=[r for r in prior['follow']['songs'] if r['song'] in titles])
    entries, pages = {}, {}
    for item in prior['files']:
        if item['song'] in titles:
            path = live/item['path']
            entries.setdefault(item['song'], {})[item['role']] = path
            if 'pages' in item:
                pages[path] = item['pages']
    if len(titles) != 24 or entries.keys() != titles:
        raise ValueError('历史迁移必须包含全部 24 首')
    result = render_library(live/'乐谱', entries, row_source=prior['html'], reported=pages,
                            editors={k:v for k,v in prior['editors'].items() if k in titles},
                            history_source=prior['history_html'], follow=follow)
    if result['files'] != [f for f in prior['files'] if f['song'] in titles]:
        raise ValueError('历史成品与现行清单不同')
    return dict(result, guitar_audio_revisions=ledger)


def prepare_upgrade_fixture(root, batch):
    prior = historical_snapshot()
    rows = deepcopy(prior['guitar_audio_revisions']['songs'])
    v1_rows = {}
    for item in follow_assets(prior['follow']):
        dst = root/item['path']
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(LIVE/item['path'], dst)
    for title in rows:
        shutil.copytree(ROOT/'钢琴工程归档'/title, root.parent/'钢琴工程归档'/title)
    for item in prior['files']:
        if item['role'] not in ROLES:
            dst = root/item['path']
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(LIVE/item['path'], dst)

    for record in prior['follow']['songs']:
        title = record['song']
        row = rows[title]
        files = {f['role']: f for f in prior['files'] if f['song'] == title}
        entry = root/record['entry']
        parts = read_parts(entry.parent)
        silence = np.zeros((row['frames'], 2), dtype='float32')

        old_clip = root/files['guitar_audio']['path']
        sf.write(old_clip, silence, audio.SAMPLE_RATE)
        old_digest = file_digest(old_clip)
        old_hashes = dict.fromkeys(ROLES, old_digest)
        for role in ROLES:
            if role != 'guitar_audio':
                shutil.copyfile(old_clip, root/files[role]['path'])
            files[role]['sha256'] = old_digest
        entry.write_bytes(recompose_audio_revision(entry, parts, old_hashes))
        record['entry_sha256'] = file_digest(entry)
        v1_rows[title] = dict(
            row, old={role: row['old'][role] for role in rev.ROLES_V1},
            new=dict(guitar_midi=files['guitar_midi']['sha256'], guitar_audio=old_digest),
            entry_sha256=record['entry_sha256'])

        new_clip = batch/files['guitar_audio']['path']
        new_clip.parent.mkdir(parents=True, exist_ok=True)
        audio.write_mp3(new_clip, silence)
        new_digest = file_digest(new_clip)
        new_hashes = dict.fromkeys(ROLES, new_digest)
        for role in ROLES:
            if role != 'guitar_audio':
                shutil.copyfile(new_clip, batch/files[role]['path'])
        row['new'].update(new_hashes)
        output = batch/record['entry']
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(recompose_audio_revision(entry, parts, new_hashes))
        row['entry_sha256'] = file_digest(output)

    runtime = batch/'跟谱/runtime'
    runtime.mkdir()
    for item in prior['follow']['runtime']:
        old_runtime = root/item['path']
        with old_runtime.open('ab') as stream:
            stream.write(b'\n/* v1 fixture */\n')
        item.update(sha256=file_digest(old_runtime), bytes=old_runtime.stat().st_size)
        shutil.copyfile(RUNTIME/old_runtime.name, runtime/old_runtime.name)
    prior['guitar_audio_revisions'] = rev.seal(rev.BASE, v1_rows)
    (root/delivery.SNAPSHOT).write_bytes(json.dumps(prior, ensure_ascii=False).encode('utf-8'))
    return prior, rows


class Library(unittest.TestCase):
    def test_transaction(self):
        rebuild.verify_only(LIVE)
        with TemporaryDirectory() as tmp, ExitStack() as transaction:
            base = Path(tmp).resolve()
            root, batch = base/'主机回传', base/'batch'
            manifest = root/delivery.SNAPSHOT
            prior, rows = prepare_upgrade_fixture(root, batch)
            (root/'.lock').write_bytes(b'0')
            for version in prior['editors'].values():
                shutil.copytree(ROOT/INSTALLED/version, base/INSTALLED/version)
            frozen = delivery._protected_cbr(base, root, prior)
            self.assertEqual(len({p.parts[0] for p in frozen[-1]}),20)
            rev.verify(prior['guitar_audio_revisions'], prior['files'], root)
            transaction.enter_context(patch.object(rev, 'PREVIOUS', file_digest(manifest)))
            transaction.enter_context(patch.object(rev, 'BASE_AUDIO_V2', rev.baseline(rows)))
            ledger = rev.seal_v2(rev.PREVIOUS,rows)
            (batch/rev.LEDGER).write_bytes(json.dumps(ledger).encode())
            self.assertEqual(rev.checksum({s:r['new']['guitar_midi'] for s,r in rows.items()}), rev.V2_MIDI_DIGEST)
            record = prior['follow']['songs'][0]
            title = record['song']
            entry = root/record['entry']
            hashes = {role: rows[title]['new'][role] for role in ROLES}
            for group,role in [('old','vocals_audio'),('new','guitar_midi')]:
                bad = deepcopy(rows)
                bad[title][group][role] = '0'*64
                with self.assertRaisesRegex(ValueError,'历史摘要|MIDI 字节'):
                    rev.verify(rev.seal_v2(rev.PREVIOUS,bad),prior['files'],root)
            with self.assertRaises(ValueError):
                recompose_audio_revision(entry,read_parts(entry.parent),dict(hashes,guitar_midi='0'*64))
            altered = read_parts(entry.parent)
            altered['guitar']['visits'][0]['start_sec'] += .01
            with self.assertRaises(ValueError):
                recompose_audio_revision(entry,altered,hashes)
            before = tree(root)
            publish = delivery.publish_cbr_audio_library
            with self.assertRaisesRegex(ValueError,'换版'):
                publish(base,batch,'0'*64)
            print('开始隔离回滚测试',flush=True)
            replace = os.replace
            applied = []

            def fail(src,dest):
                applied.append(dest)
                if len(applied)==80:
                    raise OSError('interrupt')
                replace(src,dest)

            with patch.object(os,'replace',fail):
                with self.assertRaisesRegex(OSError,'interrupt'):
                    publish(base,batch,rev.PREVIOUS,dry_run=False)
            self.assertEqual(applied[80:],applied[:79][::-1])
            self.assertEqual(before,tree(root))
            self.assertFalse((base/'全部乐谱.html').exists())
            # Damage the read-back check after the primary manifest was installed.
            def readback_failure(path):
                if path == manifest and file_digest(path) != rev.PREVIOUS:
                    return '0'*64
                return file_digest(path)

            with patch.object(delivery,'file_digest',readback_failure):
                with self.assertRaisesRegex(ValueError,'回读失败'):
                    publish(base,batch,rev.PREVIOUS,dry_run=False)
            self.assertEqual(before,tree(root))
            self.assertFalse((base/'全部乐谱.html').exists())
            client = base/'client'
            received = client/RECEIVED
            shutil.copytree(root,received)
            (received/delivery.SNAPSHOT).rename(received/'全部乐谱.download.json')
            print('开始隔离提交',flush=True)
            with patch.object(os,'replace',wraps=replace) as calls:
                result = publish(base,batch,rev.PREVIOUS,dry_run=False)
                self.assertEqual(calls.call_count,128)
                self.assertEqual(calls.call_args.args[1],manifest)
            self.assertEqual(frozen,delivery._protected_cbr(base,root,result))
            self.assertEqual(ledger,result['guitar_audio_revisions'])
            carried = dict(files=deepcopy(result['files']))
            delivery._carry_revisions(result,carried)
            self.assertEqual(carried['guitar_audio_revisions'],ledger)
            next(f for f in carried['files'] if f['role']=='original_audio')['sha256']='0'*64
            with self.assertRaises(ValueError):
                delivery._carry_revisions(result,carried)
            rebuild.verify_only(root)
            self.assertEqual(len(_catalog(published_root=root)[0]),23)
            self.assertEqual(sum(1 for _ in iter_sources(published_root=root,audit_root=ROOT,source_root=ROOT)),24)

            def receive(*opts):
                proc = subprocess.run([str(PW),'-NoProfile','-File',str(SCRIPT),'-Workspace',str(client),*opts],
                                      capture_output=True,text=True,encoding='utf8',timeout=150)
                self.assertEqual(proc.returncode,0,proc.stdout+proc.stderr)
                print(proc.stdout,flush=True)
                return proc.stdout

            for downloads,updates in ((122,96),(0,0)):
                out = receive('-FromDirectory',str(root))
                self.assertIn(f'下载 {downloads} 件',out)
                self.assertIn(f'更新 {updates} 个正式文件',out)
            receive('-CompleteOnly')
            self.assertEqual(file_digest(SCRIPT),file_digest(ROOT/'maintained'/SCRIPT.name))


class Encoding(unittest.TestCase):
    def test_frames(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'sample.mp3'
            samples = np.full((132301,2),.65,dtype='float32')
            audio.write_mp3(path,samples)
            data = path.read_bytes()
            self.assertEqual(data[36:40], b'Info')
            report = audio.validate_mp3_cbr_stream(path)
            self.assertEqual((report['frames']-report['padded'],report['padded']),(65,52))
            with self.assertRaises(audio.PeakError):
                audio.validate_mp3(path,len(samples),ceiling=.1)
            with self.assertRaises(audio.PeakError):
                audio.validate_mp3(path,len(samples),vocals=samples)
            pos = 0
            for _ in range(40):
                pos += 522 + ((data[pos+2]>>1)&1)
            for bad in (data[:36]+b'Xing'+data[40:],data[:36]+b'VBRI'+data[40:],
                        data[:pos+2]+bytes([data[pos+2]^16])+data[pos+3:],
                        data[:pos],data[:-1],data+b'junk',b'ID3\x04\0\0\xff\0\0\0'+data):
                path.write_bytes(bad)
                with self.assertRaises(ValueError):
                    audio.validate_mp3_cbr_stream(path)
            path.write_bytes(b'ID3\x04\0\0\0\0\0\x01\0'+data+b'TAG'+bytes(125))
            self.assertEqual(report,audio.validate_mp3_cbr_stream(path))
            sf.write(path,samples,44100)
            with self.assertRaises(ValueError):
                audio.validate_mp3(path,len(samples))
            audio.validate_mp3(path,len(samples),require_cbr=False)

    def test_vbr_each_role(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            prior = historical_snapshot()
            rows = prior['guitar_audio_revisions']['songs']
            title = next(iter(rows))
            clip = root/'sample.mp3'
            voice = np.zeros((44100,2))
            audio.write_mp3(clip,voice)
            for f in prior['files']:
                k,s = f['role'],f['song']
                if k in ROLES:
                    row = rows[s]
                    row['old'].setdefault(k,f['sha256'])
                    row['new'][k] = f['sha256'] = file_digest(clip)
                    if s == title:
                        (root/f['path']).parent.mkdir(parents=True,exist_ok=True)
                        shutil.copyfile(clip,root/f['path'])
            for k in ROLES:
                f, = [i for i in prior['files'] if i['song']==title and i['role']==k]
                path = root/f['path']
                sf.write(path,voice,44100)
                rows[title]['new'][k] = f['sha256'] = file_digest(path)
                with self.assertRaisesRegex(ValueError,'码率|Info'):
                    rev.verify(rev.seal_v2(rev.PREVIOUS,rows),prior['files'],root,fallback_root=LIVE)
                shutil.copyfile(clip,path)
                rows[title]['new'][k] = f['sha256'] = file_digest(path)
            import mido
            f, = [i for i in prior['files'] if i['song']==title and i['role']=='guitar_midi']
            midi = mido.MidiFile(LIVE/f['path'])
            note = next(m for t in midi.tracks for m in t if m.type=='note_on' and m.velocity)
            note.velocity = note.velocity%127+1
            midi.save(root/f['path'])
            rows[title]['new']['guitar_midi'] = f['sha256'] = file_digest(root/f['path'])
            with self.assertRaisesRegex(ValueError,'MIDI 字节'):
                rev.verify(rev.seal_v2(rev.PREVIOUS,rows),prior['files'],root)


CAPTURE = """async ([url,t])=>{
  const ctx=new AudioContext({sampleRate:44100})
  const a=new Audio()
  await ctx.suspend()
  const code=`class Capture extends AudioWorkletProcessor {
    constructor(){super();this.samples=new Float32Array(32768);this.n=0}
    process(inputs){
      const b=inputs[0][0]
      if(b){
        this.samples.set(b,this.n);this.n+=b.length
        if(this.n===this.samples.length){this.port.postMessage(this.samples);return false}
      }
      return true
    }
  }
  registerProcessor('cold',Capture)`
  const blob=URL.createObjectURL(new Blob([code],{type:'text/javascript'}))
  await ctx.audioWorklet.addModule(blob);URL.revokeObjectURL(blob)
  const node=ctx.createMediaElementSource(a), proc=new AudioWorkletNode(ctx,'cold')
  node.connect(proc);proc.connect(ctx.destination)
  try{
    // Start the rendering clock on playback. Keep Chrome’s leading silence after seeking.
    a.onplaying=()=>ctx.resume()
    return await new Promise((resolve,reject)=>{
      const timer=setTimeout(()=>reject(new Error('cold seek timeout')),8000)
      proc.port.onmessage=e=>{
        clearTimeout(timer)
        resolve([ctx.sampleRate,Array.from(e.data)])
      }
      a.onloadedmetadata=()=>{a.currentTime=t}
      a.onseeked=()=>a.play().catch(reject)
      a.onerror=()=>reject(new Error('audio load error'))
      a.src=url
    })
  }finally{
    a.pause();proc.port.close();node.disconnect();proc.disconnect();await ctx.close()
  }
}"""


def cold_seek(page,path,targets):
    from scipy.signal import correlate
    ref,rate = sf.read(path,dtype='float64',always_2d=True)
    ref = ref[:,0].copy()
    errors = []
    for t in targets:
        sr, samples = page.evaluate(CAPTURE,[path.as_uri(),t])
        if sr != rate or sr != 44100:
            raise ValueError('采样率不一致')
        x = np.asarray(samples)
        start = 12288
        y = x[start:start+16384]
        region = ref[(t-3)*sr:(t+3)*sr]
        energy = np.r_[0,np.cumsum(region**2)]
        norm = np.sqrt(np.maximum(1e-24,(energy[len(y):]-energy[:-len(y)])*np.dot(y,y)))
        coeff = correlate(region,y,mode='valid',method='fft')/norm
        peak = np.argmax(coeff)
        if not .96 <= coeff[peak] <= 1.00001:
            raise ValueError(f'{path.name} {t}s 相关系数 {coeff[peak]}')
        errors.append(float(1000*(3*sr+start-peak)/sr))
    print(path.name, np.round(errors,2),flush=True)
    return errors


class Chrome(unittest.TestCase):
    def test_cold_seek(self):
        from playwright.sync_api import sync_playwright
        from platform_runtime import CHROME
        title = '孙燕姿 - 遇见'
        prior = json.loads((LIVE/'全部乐谱.download.json').read_bytes())
        names = {f['role']:f['path'] for f in prior['files'] if f['song']==title}
        with TemporaryDirectory() as tmp, sync_playwright() as pw:
            root = Path(tmp)
            paths = [LIVE/names[role] for role in ROLES]
            for path in paths:
                audio.validate_mp3_cbr_stream(path)
            reference, rate = sf.read(LIVE/names['guitar_audio'], dtype='float32', always_2d=True)
            self.assertEqual(rate, 44100)
            vbr_path = root/'guitar-vbr.mp3'
            sf.write(vbr_path, reference, 44100)
            blank = root/'probe.html'
            blank.write_text('<!doctype html>')
            browser=pw.chromium.launch(executable_path=CHROME,headless=True,
                args=['--allow-file-access-from-files','--autoplay-policy=no-user-gesture-required'])
            print(browser.version,flush=True)
            page=browser.new_page()
            page.goto(blank.as_uri())
            targets = [30,60,90,120,150,180]
            errors = np.array([cold_seek(page, path, targets) for path in paths])
            vbr_errors = cold_seek(page, vbr_path, targets)
            browser.close()
            self.assertLessEqual(np.abs(errors).max(),40)
            self.assertLessEqual(np.ptp(errors,axis=0).max(),40)
            self.assertGreater(np.abs(vbr_errors).max(), np.abs(errors).max())
