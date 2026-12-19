"""Guitar playback and release checks. Only disposable libraries are writable."""
import io
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import mido
import numpy as np
import soundfile as sf

import guitar_audio_revisions as revisions
import score_audio_delivery as audio
from test_score_audio_delivery import note, project_with
from test_score_follow_delivery import file_digest, make_song, package, render_library, tree
from score_follow_build import entry_metadata, read_parts, recompose, write_song
import pdf_delivery as delivery


class Sound(unittest.TestCase):
    def test_levels(self):
        for kind, role, expected in [
                ('pluck','bass',[83,88,93,99]), ('pluck','harmony',[76,81,86,92]),
                ('pinch','bass',[69,74,79,85]), ('strum','bass',[66,72,78,84])]:
            def velocity(d):
                return audio._velocity(dict(role=role), 'verse', dict(kind=kind, dynamic=d,
                                                                      direction='down', strong=True))
            self.assertEqual([velocity(d) for d in ('p','mp','mf','f')], expected)
            if kind != 'strum':
                self.assertEqual(velocity(None), expected[2])
        self.assertEqual(audio._velocity({'role':'bass'}, 'verse'), 90)
        self.assertEqual(audio._velocity({}, 'verse'), 83)
        self.assertEqual(audio._velocity(dict(default_action_id='a',velocity=40), 'verse'), 76)

    def test_instrumental_bounds(self):
        for role, bounds in [('bass',(80,88)),('harmony',(74,84)),('instrumental_melody',(92,102))]:
            values = [audio._velocity(dict(role=role,velocity=v),'intro') for v in range(1,128)]
            self.assertEqual((min(values),max(values)), bounds)
            self.assertEqual(sorted(values), values)

    def test_slide_ceiling_and_soft_target(self):
        from test_instrumental_techniques import make, plan
        p,g = make((3,2),(5,2))
        plan(p)
        g['notes'][0].update(melody_accent=True,velocity=110)
        left, right = audio.performance_dynamics(g,g['notes'])
        self.assertEqual((left['velocity'],right['velocity']),(124,102))
        g['notes'][0].update(melody_accent=False,velocity=70)
        left, right = audio.performance_dynamics(g,g['notes'])
        self.assertEqual(right['velocity'], round(.85*left['velocity']))
        self.assertLess(right['velocity'],92)

    def test_action_metadata_copy(self):
        n = note('a',0,120,1,0,64,'harmony')
        g = dict(notes=[n],default_pattern_actions=[dict(kind='pinch',note_ids=['a'],start_tick=0)])
        played, = audio.performance_dynamics(g,[n])
        self.assertEqual((played['action_kind'],played['velocity']),('pinch',79))
        self.assertNotIn('action_kind',n)

    def test_synthesis_exponents(self):
        clock = SimpleNamespace(seconds=lambda t:t)
        for extra, power in [({},1.), (dict(action_kind='pinch'),1.12), (dict(action_kind='strum'),1.25),
                             (dict(legato_in='hammer_on'),1.05), (dict(melody_accent=True),1.25),
                             (dict(role='instrumental_melody'),1.05)]:
            def peak(v):
                n = dict(start_tick=0,end_tick=1,string=1,pitch_midi=69,velocity=v,**extra)
                return abs(audio.guitar_buffer([n],clock,8000,[],8000,0)).max()
            self.assertAlmostEqual(peak(100)/peak(50), 2**power, places=5)

    def test_k_weighted_sine_and_gate(self):
        for rate in (44100,48000):
            x = .1*np.sin(2*np.pi*1000*np.arange(rate*3)/rate)
            self.assertAlmostEqual(audio.integrated_lufs(x,rate),-23.,delta=.1)
            self.assertAlmostEqual(audio.integrated_lufs(np.column_stack((x,x)),rate),-20.,delta=.1)
            self.assertAlmostEqual(audio.integrated_lufs(np.r_[x,x*.01],rate),-23.,delta=.3)
        self.assertTrue(np.isneginf(audio.integrated_lufs(np.zeros(44100))))

    def test_exact_ceiling(self):
        x = np.random.default_rng(20).uniform(-1.,1.,(16000,2)).astype('float32')
        self.assertLessEqual(np.abs(audio.master_guitar_samples(x,None,[])).max(),.75)

    def test_joint_limit_and_rest_boundary(self):
        x = np.ones((13000,2),np.float32)
        x[:,1] = -1.
        vocals = x*.88
        with patch('subprocess.run',side_effect=AssertionError):
            out = audio.master_guitar_samples(x,SimpleNamespace(audio_origin_seconds=0),
                [dict(start_seconds=.1,end_seconds=.2)],vocals=vocals)
        self.assertLessEqual(abs(out).max(),.75)
        self.assertLessEqual(abs(out+vocals).max(),.958001)
        self.assertFalse(out[4410:8820].any())
        self.assertGreater(out[8820,0],.07)

    def test_existing_voice_without_full_recording(self):
        p = project_with([note('a',0,960,1,0,64,'harmony')])
        frames = audio.audio_frames(audio.SongClock(p['accepted_vocal_project']))
        with TemporaryDirectory() as root, patch('subprocess.run',side_effect=AssertionError):
            voice = Path(root)/'voice.mp3'
            audio.write_mp3(voice,np.full((frames,2),.85,np.float32))
            with patch.object(audio,'master_guitar_samples',wraps=audio.master_guitar_samples) as master:
                output = audio.deliver(p,root,'test',guitar_only=True,vocals_path=voice)
            vocals = sf.read(voice,dtype='float32')[0]
            self.assertTrue(np.array_equal(vocals,master.call_args.kwargs['vocals']))
            self.assertLess(abs(sf.read(output['guitar_audio'])[0]+vocals).max(),1.)

    def test_mp3_retry(self):
        with TemporaryDirectory() as root:
            path = Path(root)/'retry.mp3'
            x = np.full((44100,2),.25,np.float32)
            with patch.object(audio,'validate_mp3',side_effect=[audio.PeakError(),.2]) as check:
                audio.write_mp3(path,x)
            self.assertEqual(check.call_count,2)
            self.assertLess(np.mean(sf.read(path)[0]),.24)

    def test_stale_preview(self):
        from right_hand_audition import full_guitar
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder/'guitar').mkdir()
            (folder/'guitar/accompaniment_preview.ogg').touch()
            (folder/('a'*32+'.wav')).touch()
            with patch('accompaniment_export.synthesize',side_effect=lambda p,*a:p.touch()) as synth:
                args = (project_with([]),folder,'song',folder,'a'*32,False)
                first = full_guitar(*args)
                self.assertEqual(first,full_guitar(*args))
                with patch.object(audio,'PLAYBACK_DYNAMICS_VERSION','next'):
                    self.assertNotEqual(first,full_guitar(*args))
                self.assertEqual(synth.call_count,2)


def midi_bytes(count, velocity, step=1):
    data = io.BytesIO()
    midi = mido.MidiFile()
    track = midi.add_track()
    for _ in range(count):
        track.append(mido.Message('note_on',note=64,velocity=velocity))
        track.append(mido.Message('note_off',note=64,time=step,velocity=0))
    midi.save(file=data)
    return data.getvalue()


class Revision(unittest.TestCase):
    def test_event_comparison(self):
        a = midi_bytes(2,50)
        revisions.compare(a,midi_bytes(2,80))
        for bad in (midi_bytes(2,80,2),midi_bytes(1,80)):
            with self.assertRaises(ValueError):
                revisions.compare(a,bad)

    def test_all_ten_hashes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            song = '模拟'
            files = make_song(root,song)
            package(root/'stage',song,files)
            for path in files.values():
                original = path.read_bytes()
                path.write_bytes(b'wrong')
                with self.assertRaisesRegex(ValueError,'成品摘要'):
                    delivery._pack_follow(root/'stage',{song:files})
                path.write_bytes(original)

    def test_previous_digest(self):
        with TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError,'换版'):
                delivery.publish_guitar_audio_library(tmp,tmp,'0'*64)

    def check_readers(self, base, prior, result):
        import gzip
        import piano_v2_source as legacy
        from score_follow_sources import _release
        names = [r['song'] for r in prior['follow']['songs']]
        audit_rows, piano = [], {}
        for name in names[:-1]:
            old = [r for r in prior['files'] if r['song'] == name]
            refs = {r['role'].replace('original_audio','mix_audio'):
                    dict(sha256=r['sha256'],name=Path(r['path']).name)
                    for r in old if not r['role'].startswith('piano_')}
            audit_rows.append(dict(song=name,files=refs))
            piano[name] = dict(song=name,files={Path(r['path']).suffix:r for r in old
                                                if r['role'].startswith('piano_')})
        def write(name, data):
            path = base/name
            path.parent.mkdir(parents=True,exist_ok=True)
            path.write_bytes(json.dumps(data).encode())
            return file_digest(path)
        h = write(legacy.ACTIVE,dict(manifest_sha256='v1',blocked=[],excluded=names[20:-1],
                                      entries={s:dict(song=s) for s in names[:20]}))
        write(legacy.AUDIT,dict(release=dict(songs=audit_rows,manifest='v1'),
                                editor=dict(bindings_sha256=h),protected=dict(projects={})))
        write('maintained/Piano_Stage4_全库审计.json',dict(reports=piano))
        mapped = {}
        with patch.object(legacy,'RECEIVED',Path('主机回传')):
            rows,_,installed = legacy._catalog(base,revisions=mapped)
        self.assertEqual((rows,len(installed)),(audit_rows,20))
        name = names[-1]
        release = base/'独立/版本/release_v33'
        original = {r['role']:r['sha256'] for r in prior['files'] if r['song']==name}
        printed = dict(pdf_sha256=original['guitar_pdf'],midi_sha256=original['guitar_midi'],
                       source_sha256=write(release/'score/project.json',{}),
                       voice_sha256=legacy._digest({}),timeline_sha256=legacy._digest([]))
        packet = dict(song=name,binding=printed,arrangement_sha256='piano',accepted_vocal_project={},
                      actual_measure_timeline=[])
        (release/'piano.json.gz').write_bytes(gzip.compress(json.dumps(packet).encode()))
        write(release/'binding.json',dict(song=name,outputs=original,printed=printed,piano='piano',
              contents={'piano.json.gz':file_digest(release/'piano.json.gz')}))
        live = {r['role']:r for r in result['files'] if r['song']==name}
        with self.assertRaises(ValueError):
            _release(base/'独立',name,live)
        historical = {k:revisions.historical(v,mapped) for k,v in live.items()}
        self.assertEqual(_release(base/'独立',name,historical),(release,printed))

    def test_whole_batch(self):
        with TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root, batch = base/'主机回传', base/'batch'
            entries, editors, pages, rows = {}, {}, {}, {}
            archive = base/'钢琴工程归档'
            archive.mkdir()
            pair = {n:(midi_bytes(n,50),midi_bytes(n,80)) for n in (1360,1361)}
            for i in range(24):
                song = f'样曲{i}'
                files = entries[song] = make_song(root,song)
                if i < 20:
                    editors[song] = f'{i:016x}'
                for ext in ('.mxl','.musicxml'):
                    (archive/(song+ext)).write_bytes(b'score')
                old,new = pair[1360 if i<4 else 1361]
                files['guitar_midi'].write_bytes(old)
                sf.write(files['vocals_audio'],np.zeros((44100,2)),44100)
                folder = package(root/'跟谱',song,files)
                for j,part in enumerate(('guitar','piano','vocal')):
                    # 43 six-page parts plus 29 five-page parts = 403 images.
                    count = pages[files[part+'_pdf']] = 5 + (i*3+j<43)
                    path = folder/part/f'follow_{part}.json'
                    data = json.loads(path.read_bytes())
                    first = data['pages'][0]
                    for page in range(2,count+1):
                        name = f'p{page:03d}'+first['image'][4:]
                        shutil.copyfile(path.parent/first['image'],path.parent/name)
                        data['pages'].append(dict(first,page=page,image=name))
                    path.write_bytes(json.dumps(data).encode())
                entry = folder/'试听.html'
                write_song(folder,entry_metadata(entry))
                stage = {k:batch/files[k].relative_to(root) for k in revisions.ROLES}
                stage['guitar_midi'].parent.mkdir(parents=True)
                stage['guitar_midi'].write_bytes(new)
                audio.write_mp3(stage['guitar_audio'],np.zeros((44100,2)))
                proof, _, _ = revisions.compare(old,new)
                hashes = {k:file_digest(p) for k,p in stage.items()}
                page = batch/entry.relative_to(root)
                page.parent.mkdir(parents=True)
                page.write_bytes(recompose(entry,read_parts(folder),dict(hashes,guitar_pdf=file_digest(files['guitar_pdf']))))
                rows[song] = dict(proof,frames=44100,entry_sha256=file_digest(page),new=hashes,
                                  old={k:file_digest(files[k]) for k in revisions.ROLES})
            _,follow = delivery._pack_follow(root/'跟谱',entries)
            prior = render_library(root/'乐谱',entries,reported=pages,editors=editors,follow=follow)
            manifest = root/delivery.SNAPSHOT
            manifest.write_bytes(json.dumps(prior).encode())
            (root/'.lock').write_bytes(b'0')
            digest = file_digest(manifest)
            ledger = revisions.seal(digest,rows)
            (batch/revisions.LEDGER).write_bytes(json.dumps(ledger).encode())
            before = tree(root)
            publish = delivery.publish_guitar_audio_library
            with (patch.object(revisions,'BASE',digest),
                  patch.object(revisions,'BASE_EVENTS',revisions.baseline(rows))):
                result = publish(base,batch,digest,dry_run=True)
                self.assertEqual(before,tree(root))
                with patch.object(delivery,'_protected_guitar_update',
                                  side_effect=[None,ValueError('after install')]):
                    with self.assertRaisesRegex(ValueError,'after install'):
                        publish(base,batch,digest,dry_run=False)
                self.assertEqual(before,tree(root))
                self.assertFalse((base/'全部乐谱.html').exists())
                self.assertEqual(result,publish(base,batch,digest,dry_run=False))
                self.check_readers(base,prior,result)
                verified = revisions.installed(base,result,root)
                self.assertEqual([revisions.historical(f,verified) for f in result['files']],prior['files'])
                self.assertEqual(delivery.refresh_player(base,file_digest(manifest)),file_digest(manifest))
                self.assertEqual(json.loads(manifest.read_bytes())['guitar_audio_revisions'],ledger)
                result['guitar_audio_revisions']['songs'][song]['events_sha256'] = '0'*64
                result['guitar_audio_revisions'] = revisions.seal(digest, result['guitar_audio_revisions']['songs'])
                with self.assertRaisesRegex(ValueError, '原始事件'):
                    revisions.installed(base,result,root)
                result['guitar_audio_revisions']['songs'][song]['notes'] += 1
                with self.assertRaises(ValueError):
                    revisions.installed(base,result,root)
