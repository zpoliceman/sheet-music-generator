"""Original-seconds gate, pitch-specific evidence and atomic cache regressions."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import json
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

import instrumental_entry_gate as gate_module
import instrumental_melody_v2 as melody_module
from instrumental_entry_gate import build_entry_gate
from instrumental_melody_v2 import extract_melody
from instrumental_source_melody import fingerprint

RATE = 16000


def tone(pitch, duration, amplitude=.12, decay=.18):
    t = np.arange(round(RATE*duration))/RATE
    hz = 440*2**((pitch-69)/12)
    return amplitude*(1-np.exp(-t/.006))*np.exp(-t/decay)*np.sin(2*np.pi*hz*t)


class AcousticV2Tests(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.vocal = {'timing': {'knots':[{'quarter':0,'seconds':0},{'quarter':8,'seconds':4}],
                                 'score_start_quarter':0}, 'statistics':{'bar_ticks':1920,'total_ticks':3840},
                      'quantized_notes':[]}
        self.shared = {'sections':[{'kind':'intro','start_tick':0,'end_tick':3840,
                                   'start_seconds':0.,'end_seconds':4.}], 'input_binding':{'sources':{}}}

    def bind(self, name, data, offset=0.):
        path = self.folder/(name+'.wav')
        sf.write(path,data,RATE,subtype='FLOAT')
        self.shared['input_binding']['sources'][name] = {'path':str(path),'offset_seconds':offset,
                                                        'sha256':gate_module.digest_file(path)}

    def gate(self):
        return build_entry_gate(self.shared,self.vocal,{})

    def has(self, report, state, t):
        return any(i['start_seconds'] <= t < i['end_seconds'] for i in report[state+'_intervals'])

    def test_quiet_single_attack_ringout_and_reopening(self):
        y = np.zeros(RATE*4)
        y[RATE:2*RATE] += tone(72,1.,.00065,.27)
        y[3*RATE:] += tone(76,1.,.22,.20)
        self.bind('mix', y)
        report = self.gate()
        self.assertTrue(self.has(report,'rest',.6))
        self.assertTrue(self.has(report,'allowed_onset',1.04))
        self.assertTrue(self.has(report,'ringout',1.65))
        self.assertTrue(self.has(report,'allowed_onset',3.04))
        self.assertEqual(report,self.gate())
        rows = extract_melody(self.shared,self.vocal,{},report)['notes']
        self.assertTrue(any(abs(n['source_start_seconds']-1)<.15 and n['pitch_midi']==72 for n in rows))

    def test_background_and_independent_backing(self):
        rng = np.random.default_rng(71)
        noise = rng.normal(0,.004,RATE*4)*np.linspace(.1,1.,RATE*4)
        self.bind('mix',noise)
        self.bind('accompaniment',noise*.025)
        self.assertTrue(self.has(self.gate(),'rest',1.2))
        y = np.zeros_like(noise)
        y[RATE:2*RATE] = tone(67,1.,.018,.23)
        self.bind('accompaniment',y)
        self.assertTrue(self.has(self.gate(),'allowed_onset',1.06))

    def test_lyric_veto_and_all_instrumental_sections(self):
        self.bind('mix',np.zeros(RATE*4))
        self.vocal['quantized_notes'] = [{'lyric_index':0,'start_seconds':1.05,'end_seconds':1.2,
                                         'start_tick':1152,'end_tick':1440}]
        self.shared['sections'] = [
            {'kind':kind,'start_seconds':a,'end_seconds':b,'start_tick':round(960*a),'end_tick':round(960*b)}
            for kind,a,b in [('intro',0.,1.),('interlude',1.,2.),('vocal',2.,3.),('outro',3.,4.)]]
        report = self.gate()
        self.assertEqual({r['section'] for r in report['rest_intervals']},{'intro','interlude','outro'})
        for t in [1.1,1.4,2.5]:
            self.assertFalse(self.has(report,'rest',t))

    def test_missing_audio_and_different_source_offsets(self):
        self.assertFalse(self.gate()['source_bindings'])
        self.assertFalse(extract_melody(self.shared,self.vocal,{},self.gate())['notes'])
        self.bind('mix', np.zeros(RATE*4))
        self.bind('other',tone(64,.50),1.15)
        self.bind('bass',tone(43,.17),3.1)
        report = self.gate()
        self.assertEqual(report['source_bindings']['other']['offset_seconds'],1.15)
        self.assertTrue(self.has(report,'allowed_onset',1.19))
        rows = extract_melody(self.shared,self.vocal,{},report)['notes']
        self.assertTrue(all(1.08 < row['source_start_seconds'] < 1.72 for row in rows))

    def test_forbidden_reference_path_rejected_before_open(self):
        self.shared['input_binding']['sources']['mix'] = {'path':str(self.folder/'参考资料'/'track.wav')}
        with self.assertRaisesRegex(ValueError,'参考资料'):
            self.gate()

    def test_child_harmonic_vs_independent_attack_and_release(self):
        times = np.arange(0,2,.01)
        amp = np.zeros((len(times),88))
        parent, child = 48-21,60-21
        def env(at,decay):
            return np.where(times>=at,np.exp(-(times-at)/decay),0.)
        amp[:,parent] = env(.50,.7)
        amp[:,child] = amp[:,parent]*.25
        at = np.array([1.]*88)
        def penalty():
            return melody_module._harmonic_penalty(times,amp,.50,child,at,at,amp.max(axis=0))
        self.assertGreater(penalty(),1.)
        amp[:,child] = env(.56,.14)*.33
        self.assertEqual(penalty(),0.)
        release = melody_module._release((times,amp),{'source_start_seconds':.56,'pitch_midi':60},1.8)
        self.assertGreater(release,.70)
        self.assertLess(release,.88)

    def test_model_established_fundamental_vs_independent_upper(self):
        t = np.arange(50)*.01
        band = np.zeros((len(t),88))
        parent,child = 63-21,75-21
        curve = np.maximum(0.,1.-abs(t-.28)/.14)
        band[:,parent] = curve*.89
        band[:,child] = curve
        onset,active = np.zeros(88),np.zeros(88)
        onset[[parent,child]] = [.94,.64]
        active[[parent,child]] = [.73,.27]
        def penalty():
            return melody_module._harmonic_penalty(t,band,.18,child,onset,active,band.max(axis=0))
        self.assertGreater(penalty(),1.)
        band[:,child] = np.maximum(0.,1.-abs(t-.39)/.10)
        self.assertEqual(penalty(),0.)

    def test_true_high_order_upper_voice_has_own_harmonics(self):
        t = np.arange(50)*.01
        band = np.zeros((len(t),88))
        parent,child = 51-21,82-21
        envelope = np.maximum(0.,1.-abs(t-.28)/.12)
        band[:,parent] = 1.75*envelope
        band[:,child] = envelope
        onset,active = np.zeros(88),np.zeros(88)
        onset[[parent,child]] = [.92,.74]
        active[[parent,child]] = [.81,.25]
        def penalty():
            return melody_module._harmonic_penalty(t,band,.18,child,onset,active,band.max(axis=0))
        self.assertGreater(penalty(),1.)
        band[:,child+12] = envelope*.38
        self.assertEqual(penalty(),0.)

    def test_risky_old_high_pitch_competes_with_a_real_simultaneous_mid_voice(self):
        t = np.arange(31)*.04
        q,h = 64-21,75-21
        x = t[10]
        band = np.zeros((len(t),88))
        # The historical high note already rings before the attack. The middle
        # note starts here and supplies the only independently articulated line.
        band[:,h] = .8
        band[10:13,h] = 1.
        band[10:,q] = np.exp(-np.arange(len(t)-10)/12.)
        active = np.zeros_like(band)
        active[10:14,[q,h]] = [.68,.52]
        onset = np.zeros_like(band)
        onset[10,[q,h]] = [.83,.50]
        track = dict(times=t,note=active,onset=onset,spectral=band)
        def claim(at,p):
            return dict(source_start_seconds=at,pitch_midi=p)
        groups = melody_module._candidates(x,claim(x,75),track,(t,band),65.,
                                            claim(.10,65),claim(.65,64))
        self.assertEqual(melody_module._select([groups])[0]['pitch_midi'],64)
        self.assertNotIn(75,[r['pitch_midi'] for r in groups])

    def test_quick_upper_excursion_needs_independent_support(self):
        t = np.arange(24)*.04
        bands = np.zeros((len(t),88))
        bands[:,79-21],bands[:,87-21] = 90.,25.
        track = {'times':t,'spectral':bands}
        notes = [dict(pitch_midi=p,source_start_seconds=x,onset_strength=o,attack_rise=r)
                 for p,x,o,r in [(79,.1,.76,.90),(87,.5,.51,.61),(79,.67,.79,.78)]]
        self.assertEqual([r['pitch_midi'] for r in melody_module._principal_attacks(notes,track)],[79,79])
        notes[1]['attack_rise'] = .93
        self.assertEqual(melody_module._principal_attacks(notes,track),notes)

    def test_cross_frame_upper_and_moving_middle_voice(self):
        # 48 remains loud throughout; the upper legato activation follows
        # its onset by two model frames. A new middle attack then replaces it.
        t = np.arange(24)*.04
        shape = (len(t),88)
        note,on,band = [np.zeros(shape) for _ in range(3)]
        for p,idx,amplitude in [(48,2,12.),(74,4,1.8),(62,12,4.)]:
            q = p-21
            on[idx,q] = .88
            note[idx+2:,q] = .72
            band[idx:,q] = amplitude*np.exp(-np.arange(len(t)-idx)/14.)
        data = {'times':t,'note':note,'onset':on,'spectral':band}
        for x,p in [(.16,74),(.48,62)]:
            c = melody_module._candidates(x,None,data,(t,band),66.)
            self.assertEqual(c[0]['pitch_midi'],p)

    def use_test_model(self):
        # Cache validation hashes the file without running inference.
        model = self.folder/'model.fixture'
        model.write_bytes(b'test model for cache binding')
        self.enterContext(patch.object(melody_module, 'MODEL_REL', model))

    def make_cache(self, folder, bad_times=False, bad_shape=False):
        folder.mkdir(parents=True,exist_ok=True)
        src = self.shared['input_binding']['sources']['other']
        policy = {'inference_version':1,'frame_aggregation':4,'source_sha256':src['sha256'],
                  'offset_seconds':src['offset_seconds'],
                  'model_sha256':gate_module.digest_file(melody_module.ROOT/melody_module.MODEL_REL)}
        path = folder/('polyphonic_'+fingerprint(policy)[:24]+'.npz')
        t = np.array([1.,1. if bad_times else 1.04,1.08])
        z = np.zeros((3,88))
        np.savez_compressed(path,times=t,note=z,onset=z[:,:86] if bad_shape else z,spectral=z)
        path.with_suffix('.json').write_text(json.dumps({'source_name':'other','binding':policy,
                     'npz_sha256':gate_module.digest_file(path)}),encoding='utf8')
        return path

    def test_same_pitch_repluck_requires_an_acoustic_valley(self):
        t = np.arange(40)*.01
        band = np.zeros((40,88))
        band[:,67-21] = np.linspace(0,1.,40)
        rows = [{'source_start_seconds':x,'pitch_midi':67} for x in (.05,.20)]
        self.assertEqual(len(melody_module._single_attack(rows,(t,band))),1)
        band[11:16,67-21] *= .25
        self.assertEqual(len(melody_module._single_attack(rows,(t,band))),2)
        band[:,67-21] = 1.
        rows[-1]['verified_repluck'] = True
        self.assertEqual(len(melody_module._single_attack(rows,(t,band))),1)

    def test_between_grid_pickup_window_survives_to_fingering(self):
        self.bind('mix',tone(72,1.))
        gate = self.gate()
        gate['allowed_onset_intervals'] = [dict(section='intro',section_id='instrumental_section_001',
                start_seconds=.145,end_seconds=.183,start_tick=140,end_tick=176)]
        candidate = dict(pitch_midi=72,source_start_seconds=.160,onset_strength=.8,
                         relative_peak=1.,voice_weight=.9,score=2.)
        with patch.object(melody_module,'_event_groups',return_value=[[candidate]]):
            rows = extract_melody(self.shared,self.vocal,{},gate)['notes']
        self.assertEqual([(r['source_start_seconds'],r['start_tick']) for r in rows],[(.160,154)])

    def test_cache_hash_shape_time_and_no_double_offset(self):
        self.use_test_model()
        self.bind('other',tone(60,.4),1.)
        bindings = self.shared['input_binding']['sources']
        def read():
            return melody_module._cache(self.shared,{},bindings,self.folder,None)[0]
        path = self.make_cache(self.folder)
        self.assertEqual(read()['times'][0],1.)
        self.make_cache(self.folder,bad_times=True)
        with self.assertRaisesRegex(ValueError,'时间戳'):
            read()
        self.make_cache(self.folder,bad_shape=True)
        with self.assertRaisesRegex(ValueError,'阵列'):
            read()
        path.write_bytes(path.read_bytes()+b'x')
        with self.assertRaisesRegex(ValueError,'SHA-256'):
            read()

    def test_two_attacks_before_first_score_beat(self):
        self.bind('mix',tone(72,1.))
        self.vocal['timing']['knots'] = [{'quarter':0,'seconds':.55},{'quarter':8,'seconds':4.55}]
        gate = self.gate()
        gate['allowed_onset_intervals'] = [dict(section='intro',section_id='instrumental_section_001',
                 start_seconds=0.,end_seconds=1.,start_tick=0,end_tick=432)]
        def candidate(x,p):
            return {'pitch_midi':p,'source_start_seconds':x,'onset_strength':.8,
                    'relative_peak':1.,'voice_weight':.9,'score':2.}
        with patch.object(melody_module,'_event_groups',return_value=[
                [candidate(.10,70)],[candidate(.49,61)]]):
            rows = extract_melody(self.shared,self.vocal,{},gate)['notes']
        self.assertEqual([r['source_start_seconds'] for r in rows],[.10,.49])
        self.assertLess(rows[0]['start_tick'],rows[1]['start_tick'])

    def test_distant_high_handover_does_not_select_earlier_overtone(self):
        def candidate(x,p,score):
            return dict(source_start_seconds=x,pitch_midi=p,score=score)
        groups = [[candidate(.18,63,3.06),candidate(.18,97,2.25)],[candidate(1.02,97,3.04)]]
        self.assertEqual([r['pitch_midi'] for r in melody_module._select(groups)],[63,97])

    def test_project_bound_sha_independent_of_cache_sidecar(self):
        self.use_test_model()
        self.bind('other',tone(60,.4),1.)
        path = self.make_cache(self.folder)
        guitar = {'guitar_voice_plan':{'articulation':{'attack_checks':{'note':{
                'source':'other','evidence_path':str(path),'evidence_sha256':'f'*64}}}}}
        with self.assertRaisesRegex(ValueError,'工程记录'):
            melody_module._cache(self.shared,guitar,self.shared['input_binding']['sources'],None,None)

    def test_atomic_cache_publish_and_failure(self):
        self.use_test_model()
        self.bind('other',tone(60,.4),1.)
        src = self.shared['input_binding']['sources']
        out = self.folder/'detached'
        barrier = Barrier(2)
        def mock_track(name,source,folder):
            path = self.make_cache(Path(folder))
            barrier.wait(timeout=5)
            return {'path':str(path)}
        def read():
            return melody_module._cache(self.shared,{},src,None,out)[1]
        with patch.object(melody_module,'track_evidence',side_effect=mock_track):
            with ThreadPoolExecutor(max_workers=2) as pool:
                answers = list(pool.map(lambda _:read(),range(2)))
        self.assertEqual(answers[0],answers[1])
        self.assertEqual(len(list(out.iterdir())),1)
        self.assertEqual(answers[0],read())
        out = self.folder/'failure'
        with patch.object(melody_module,'track_evidence',side_effect=RuntimeError('failed')):
            with self.assertRaises(RuntimeError):
                read()
        self.assertEqual(list(out.iterdir()),[])


if __name__ == '__main__':
    unittest.main()
