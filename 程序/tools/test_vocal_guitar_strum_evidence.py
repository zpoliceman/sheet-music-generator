"""分轨、聚类和原曲时间投影。音频和四视图缓存全部在临时目录构造。"""
import gzip
from hashlib import sha256
import json
from pathlib import Path
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

import polyphonic_ir_v3 as poly
import vocal_guitar_strum_evidence as ev
from default_guitar_patterns import load_patterns
from default_guitar_realization import apply_default_right_hand, _windows
from test_instrumental_v2 import fixture
from test_instrumental_rhythm_v2 import note

LIBRARY, DIGEST = load_patterns()
FOLK = 'D_STRUM_4_4_FOLK8'


def song(count=8, meter=(4,4), bpm=90):
    ticks = 1920*meter[0]//meter[1]
    project = fixture([note(i*ticks,section='vocal') for i in range(count)], count=count,kind='vocal',meter=meter)
    project['accepted_vocal_project']['timing']['steady_tempo_bpm'] = bpm
    shared = project['shared_analysis']
    shared['input_binding'] = dict(sources={k:dict(sha256=c*64,offset_seconds=0.)
                                            for k,c in [('other','a'),('accompaniment','b')]})
    shared['harmony_windows'] = [dict(start_tick=i*ticks,end_tick=(i+1)*ticks,accompaniment_rms=.02,
                                     harmonic_rms=.02,drum_rms=0.,drum_ratio=0.) for i in range(count)]
    shared['measure_textures'] = [dict(start_tick=i*ticks,kind='arpeggio') for i in range(count)]
    return project


def onset(tick,pitch,family='guitar',pan=0.,**kw):
    program = dict(guitar=25,piano=0,strings_ensemble=48,drums=0).get(family,0)
    return dict(start=tick/960,pitch=pitch,family=family,program=program,pan=pan,rel_e=.7,
                views=set(poly.VIEWS),**kw)


def chords(project, indices, family='guitar', pitches=(48,52,55), pan=0., offsets=(0,480,720,1200,1440,1680)):
    events = []
    for i in indices:
        bar = project['harmony_v2']['measures'][i]
        project['shared_analysis']['harmony_windows'][i].update(accompaniment_rms=.08,harmonic_rms=.08)
        for t in offsets:
            if bar['start_tick']+t < bar['end_tick']:
                events.extend(onset(bar['start_tick']+t+j*6,p,family,pan) for j,p in enumerate(pitches))
    return events


def packed(project,events):
    shared = project['shared_analysis']
    sources = shared['input_binding']['sources']
    payload = dict(key=poly.cache_key(poly.cache_policy(sources['other']['sha256'],
                                                        sources['accompaniment']['sha256'])),cache_sha256='c'*64)
    end = project['accepted_vocal_project']['statistics']['total_ticks']
    return ev.pack_evidence(shared,sources,payload,dict(start_us=0,end_us=round(end/960*ev.US)),events)


def planned(project,events):
    return apply_default_right_hand(project,policy_version='v2.1',vocal_strum_evidence=packed(project,events))


def cache_fixture(folder,count=4):
    """实际读写声波和带模型绑定的压缩缓存，不调用转录模型。"""
    duration = count*2
    sr = 16000
    t = np.arange(duration*sr)/sr
    signal = sum(.07*np.sin(2*np.pi*440*2**((p-69)/12)*t) for p in (48,52,55))
    signal *= np.exp(-6*(t%.5))
    path = Path(folder)/'other.wav'
    sf.write(path,np.stack([signal,signal],axis=1),sr)
    sha = sha256(path.read_bytes()).hexdigest()
    sources = {k:dict(path=str(path),sha256=sha,offset_seconds=0.) for k in ('other','accompaniment')}
    model = poly.cache_policy(sha,sha)
    key = poly.cache_key(model)
    tracks = {view:[dict(start=i*.5+j*.006,end=i*.5+.30,pitch=p,family='guitar',program=25)
                    for i in range(count*4) for j,p in enumerate((48,52,55))] for view in poly.VIEWS}
    payload = dict(binding=model,key=key,schema_version=poly.SCHEMA_VERSION,duration_seconds=duration,
                   sample_rate=sr,channels=2,tracks=tracks)
    cache = Path(folder)/f'ymt3_v1_{key}.json.gz'
    cache.write_bytes(gzip.compress(json.dumps(payload).encode(),mtime=0))
    return sources,cache


class VocalEvidence(unittest.TestCase):
    def test_four_views_single_attack_and_real_cleaner(self):
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as folder:
            sources,cache = cache_fixture(folder)
            record = ev.extract_evidence(dict(input_binding=dict(sources=sources)),cache_dir=folder)
            notes = list(ev.observations(record))
            self.assertEqual(record['cache_sha256'],sha256(cache.read_bytes()).hexdigest())
            self.assertEqual(len(notes),48)
            self.assertEqual({n['views_count'] for n in notes},{4})
            self.assertLess(len(record['events']),len(notes)*23)

    def test_is_drum_artifacts_octave_and_offset(self):
        base = dict(pitch=48,start=.1,end=.4,program=25,family='guitar')
        rows = [base,dict(base,pitch=60),dict(base,pitch=52,percussive_artifact=True),
                dict(base,pitch=55,is_drum=True),dict(base,pitch=56,family='drums'),
                dict(base,pitch=57,program=115),dict(base,pitch=58),dict(base,pitch=59,program=125)]
        tracks = {v:[dict(n,start=n['start']+(.02 if v=='acc_mid' else 0)) for n in rows] for v in poly.VIEWS}
        bindings = dict(other=dict(path='other',offset_seconds=.05),accompaniment=dict(offset_seconds=.03))
        with patch.object(poly,'StereoAnalyzer') as analyzer:
            mock = analyzer.return_value
            mock.measure_note.return_value = dict(pan=0.,rise_dom=.1,rel_e=.3,oct_below_ratio=4.,acoustic_source='other')
            mock.note_diagnostics.side_effect = lambda s,p,e:dict(drum_band_share=.95 if p==58 else 0.,harmonicity=.01)
            result = list(ev._clean(dict(tracks=tracks),bindings,.05,2.))
        self.assertEqual([(n['pitch'],n['start'],len(n['views'])) for n in result],[(48,.15,4)])

    def test_cluster_head_and_distinct_pitch(self):
        notes = [dict(time_us=t,pitch=48) for t in (0,48000,49000)]
        self.assertEqual(list(map(len,ev._onset_clusters(notes))),[2,1])
        p = song()
        events = chords(p,range(8),pitches=(48,48,52))
        self.assertEqual(planned(p,events)['sections'][0]['acoustic_strum']['ge3'],0)

    def test_unplugged_chorus_and_first_window(self):
        for start in (0,4):
            p = song()
            plan = planned(p,chords(p,range(start,8)))
            self.assertEqual(plan['strum_bar_count'],8-start)
            self.assertEqual(plan['sections'][0]['acoustic_strum']['triggered'],start==0)
            self.assertIn(plan['sections'][-1]['dynamic'],('mf','f'))

    def test_separated_piano_does_not_dilute_or_supply_guitar_chords(self):
        for pitches,expected in (((48,52,55),4),((48,),0)):
            p = song()
            notes = chords(p,range(4,8),pan=-.65,pitches=pitches)
            notes += chords(p,range(4,8),'piano',pan=.72,offsets=range(0,1920,120))
            plan = planned(p,notes)
            m = plan['sections'][-1]['acoustic_strum']
            self.assertEqual(m['guitar_share'],1.)
            self.assertEqual(m['streams'],{'left':4})
            self.assertGreater(m['mix_piano_share'],.5)
            self.assertEqual(m['piano_ge3'],64)
            self.assertEqual(plan['strum_bar_count'],expected)

    def test_two_panned_guitar_lines_cannot_form_a_mixed_triad(self):
        p = song()
        notes = chords(p,range(8),pitches=(48,52),pan=-.6)
        notes += chords(p,range(8),pitches=(55,),pan=.6)
        plan = planned(p,notes)
        self.assertEqual(plan['strum_bar_count'],0)
        self.assertEqual(plan['sections'][0]['acoustic_strum']['streams'],{'split':4})

    def test_same_denominator_and_rejection_of_loud_piano_or_strings(self):
        for family in ('piano','strings_ensemble'):
            for guitar in (False,True):
                p = song()
                notes = chords(p,range(4,8),family,offsets=range(0,1920,120))
                if guitar:
                    notes += chords(p,range(4,8),offsets=range(0,1920,240))
                plan = planned(p,notes)
                m = plan['sections'][-1]['acoustic_strum']
                self.assertAlmostEqual(m['lift_db'],12.04,places=2)
                self.assertAlmostEqual(m[family.split('_')[0]+'_share']+m['guitar_share'],1.)
                self.assertEqual(plan['strum_bar_count'],0)

    def test_eighth_sixteenth_and_one_strong_chord(self):
        for gap in (120,240):
            p = song()
            notes = chords(p,range(4,8),pitches=(48,),offsets=range(0,1920,gap))
            notes += chords(p,[5],offsets=[0])
            self.assertEqual(planned(p,notes)['strum_bar_count'],0)

    def test_partial_bar_capo_and_time_reprojection(self):
        p = song()
        e = packed(p,chords(p,[0],pitches=(50,54,57),offsets=[0,480,1440]))
        bars = [r for r,_,_ in _windows(p)]
        bars[0]['ranges'] = [[0,960]]
        first = ev.project_bars(p,bars,e)[0]
        self.assertEqual(first['ge3_per_4beat'],4.)
        self.assertEqual(first['covered_ticks'],960)
        self.assertLess(first['chord_match'],.5)
        chord = p['harmony_v2']['measures'][0]['events'][0]
        chord.update(capo=2,root_pc=2,bass_pc=2)
        self.assertEqual(ev.project_bars(p,bars,e)[0]['chord_match'],1.)
        chord.update(root_pc=None)
        self.assertEqual(ev.project_bars(p,bars,e)[0]['chord_match'],1.)
        p['accepted_vocal_project']['timing']['score_start_quarter'] = 2
        self.assertEqual(ev.project_bars(p,bars,e)[0]['ge3'],1)
        self.assertFalse(ev.project_bars(p,bars,e)[-1]['valid'])
