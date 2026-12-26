"""里程碑 1。以源音、真实分轨样本、允许起音和重放工程分别验收。"""
from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
import gzip
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from types import SimpleNamespace

import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
import accompaniment_plan_v38 as shared
import accompaniment_observations_v38 as obs
import accompaniment_policy as policy
import default_guitar_song_plan_v24 as right
from guitar_instrumental_expression import reference_vocal
import instrumental_pure_strum_v4 as pure
import piano_v2_notation
from source_timing_revision import rebuild_events
import test_default_guitar_strum_replay as fixtures
import test_strum_transcription_v37 as v37
from test_harmony_v2_round3 import fixture
import vocal_cleanup_v38 as voice


def note(i,t,d=240,lyric=None,**kwargs):
    return dict(dict(id=str(i),role='turn',pitch_midi=60,confidence=.34,
                     start_tick=t,end_tick=t+d,start_seconds=t/960,end_seconds=(t+d)/960,
                     playback_start_tick=t,playback_end_tick=t+d,lyric_index=lyric),**kwargs)


def original(*notes):
    v = fixture(4)['accepted_vocal_project']
    v.update(quantized_notes=list(notes),tempo_events=[dict(tick=0,bpm=120)],
             lyrics=dict(characters=[dict(index=0,text='啊')]))
    rebuild_events(v,v['timing']['measure_timeline'])
    return v


def measures(v):
    return {n['id']:dict(start_us=round(n['start_seconds']*1e6),end_us=round(n['end_seconds']*1e6),
                         relative_db=-46,voice_db=-67,backing_db=-21,independence_db=0,leak_refs=[1])
            for n in v['quantized_notes']}


class Vocal(TestCase):
    def test_lyric_zero_and_cross_bar_chain_and_ghost(self):
        v = original(note(0,1680,480,0),note(1,2640,1440))
        before = deepcopy(v)
        v['events'][0]['special'] = 'keep'
        after = voice.derive(v,measures(v),{})
        self.assertEqual(after[voice.KEY]['record']['removed'],['1'])
        self.assertEqual(after['events'][0]['special'],'keep')
        self.assertEqual([e for e in after['events'] if e.get('piece_id')=='0'],
                         [e for e in before['events'] if e.get('piece_id')=='0'])
        self.assertFalse(any(e.get('piece_id')=='1' for e in after['events']))
        self.assertEqual(after['lyric_mapping'],before['lyric_mapping'])
        self.assertEqual(after['timing'],before['timing'])
        self.assertEqual(after['tempo_events'],before['tempo_events'])
        for m in range(1,5):
            self.assertEqual(sum(e['duration_ticks'] for e in after['events'] if e['measure']==m),1920)
        self.assertEqual(voice.predecessor(after),v)
        self.assertEqual(after,voice.derive(v,measures(v),{}))

    def test_anchors_review_and_original_map(self):
        v = original(note(0,0,240,0,source_note_id='chain'),note(1,240,source_note_id='chain'),
                     note(2,480,manual_revision=True),note(3,720,confirmed_word=True),
                     note(4,960,0,grace=True,anchor_id='5'),note(5,960))
        v['quantized_notes'][0]['lyric_index']=None
        v['events'][0].pop('lyric',None)
        v['events'][0]['lyric_index']=None
        self.assertEqual(voice.derive(v,measures(v),{})['quantized_notes'],v['quantized_notes'])

    def test_strong_wordless_transition_and_short_breath(self):
        v = original(note(1,0,confidence=.6),note(2,240,confidence=.33),note(3,480,confidence=.98),note(4,1920,confidence=.94),
                     note(5,3120),note(6,4800))
        m = measures(v)
        for i in ('1','3'):
            m[i].update(voice_db=-15,relative_db=6)
        m['5']['leak_refs']=[]
        m['6']['independence_db']=8
        self.assertEqual([r['kind'] for r in voice.classify(v,m)],
                         ['wordless_vocal']*3+['short_breath','uncertain','uncertain'])

    def test_low_register_impact_and_group_of_four(self):
        # cpt 原分轨实测，包含两枚没有同音泄漏引用的音。
        values = [(44,.115,-11.52,1.28,0),(48,.117,-23.91,2.65,0),
                  (55,.357,-29.28,6.8,4),(51,.323,-25.87,-3.16,9),(50,.45,-36.91,4.05,24)]
        for shift in (0,7):
            notes = [note(0,0,240,0,pitch_midi=58+shift)]
            for i,(p,conf,_,_,_) in enumerate(values,1):
                notes.append(note(i,960 if i==1 else 1920+240*(i-2),pitch_midi=p+shift,confidence=conf))
            v = original(*notes)
            m = measures(v)
            for i,(_,_,db,ind,refs) in enumerate(values,1):
                m[str(i)].update(relative_db=db,backing_db=-14.5,voice_db=-14.5+db,
                                  independence_db=ind,leak_refs=list(range(refs)))
            cleaned = voice.derive(v,m,{})
            r = cleaned[voice.KEY]['record']
            self.assertEqual(r['removed'],['1','2','3','4','5'])
            self.assertEqual(r['decisions'][1]['bleed_reason'],'low_register_impact')
            self.assertFalse(r['decisions'][1]['strong'])
            self.assertAlmostEqual(r['decisions'][2]['phrase_stats']['median_confidence'],.34)
            self.assertEqual(voice.predecessor(cleaned),v)
            m['1'].update(backing_db=-60)
            m['2'].update(independence_db=12,relative_db=-5,voice_db=-19)
            self.assertFalse(voice.derive(v,m,{})[voice.KEY]['record']['removed'])

    def test_tonal_support_required_and_in_range_stable_note(self):
        v = original(note(0,0,240,0,pitch_midi=51),note(1,960,confidence=.449,pitch_midi=65),
                     note(2,1440,1440,pitch_midi=58,confidence=.315,
                          stable_duration_seconds=.79,independent_pitch_support=.88),
                     note(3,3840,pitch_midi=49,confidence=.115))
        m = measures(v)
        m['1'].update(relative_db=-44.64,independence_db=5.22)
        m['2'].update(relative_db=-24.75,independence_db=6.49)
        m['3'].update(relative_db=-11.52,voice_db=-26,independence_db=1.28)
        rows = list(voice.classify(v,m))
        self.assertFalse(any(r['kind']=='bleed_ghost' for r in rows))
        self.assertFalse(rows[-1]['strong'])
        self.assertEqual(rows[-1]['kind'],'uncertain')

    def test_single_voice_copy_offset_fades_and_no_source_write(self):
        v = original(note(1,960,480))
        raw = np.ones((2000,2),dtype=np.float32)
        derived = voice.derive(v,measures(v),{})
        copy = voice.audition(raw,1000,.25,derived)
        self.assertTrue((raw==1).all())
        self.assertEqual(copy.shape,raw.shape)
        self.assertTrue((copy[:750]==1).all() and (copy[1250:]==1).all())
        self.assertTrue((copy[756:1244]==0).all())
        self.assertTrue(0<copy[752,0]<1 and 0<copy[1247,0]<1)

    def test_measure_real_leak_and_conservative_missing_evidence(self):
        with TemporaryDirectory() as tmp:
            x = .5*np.sin(2*np.pi*261.63*np.arange(32000)/16000)
            tracks = {}
            for name,gain in [('vocals',.002),('accompaniment',1)]:
                path = Path(tmp)/(name+'.wav')
                sf.write(path,x*gain,16000)
                tracks[name]=dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),offset_seconds=.125)
            p = dict(input_binding=dict(sources=tracks))
            v = original(note(0,0,60),note(1,480))
            r = dict(source_bindings=obs.bindings(p),events=[dict(id=1,family='guitar',pitch=60,
                       start_us=420000,end_us=900000,band_db=-20.)])
            data = obs.measure_vocal(v,p,r,tmp)
            self.assertIsNone(data['0']['relative_db'])
            self.assertLess(data['1']['relative_db'],-50)
            self.assertEqual(voice.derive(v,data,r['source_bindings'])[voice.KEY]['record']['removed'],['1'])
            for spec in tracks.values():
                self.assertEqual(spec['sha256'],sha256(Path(spec['path']).read_bytes()).hexdigest())

    def test_audition_file_and_clean_melody(self):
        from right_hand_audition import song_audio
        from score_audio_delivery import melody_preview
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            cache = folder/'audition'
            path = folder/'vocals.wav'
            rate = 16000
            sf.write(path,np.full((2*rate,2),.2),rate)
            raw = path.read_bytes()
            track = dict(path=str(path),sha256=sha256(raw).hexdigest(),offset_seconds=.125,duration_seconds=2.)
            shared_data = dict(input_binding=dict(sources=dict(mix=track,vocals=track)))
            v = original(note(0,240,240,0),note(1,960,480))
            clean = voice.derive(v,measures(v),obs.bindings(shared_data))
            p = dict(accepted_vocal_project=clean,shared_analysis=shared_data)
            result = song_audio(p,folder,'test',cache)['tracks']
            solo = cache/Path(result['vocals']['url']).name
            melody = cache/Path(result['melody']['url']).name
            samples,sr = sf.read(solo)
            self.assertEqual((sr,len(samples),result['vocals']['origin']),(rate,2*rate,.125))
            self.assertTrue((samples[14500:21500]==0).all())
            self.assertTrue((samples[1000:13000]>.1).all())
            self.assertEqual(path.read_bytes(),raw)
            self.assertEqual([n['id'] for n in melody_preview(clean)['notes']],['0'])
            audio,sr = sf.read(melody)
            self.assertGreater(np.abs(audio[:sr]).max(),0)
            self.assertEqual(np.abs(audio[sr:]).max(),0)

    def test_actual_repeat_route(self):
        v = original(note(0,1680,480,0),note(1,4800,confidence=.98))
        v = voice.derive(v,measures(v),{})
        plan = dict(actual_measure_timeline=v['timing']['measure_timeline'],
                    route=[dict(first=1,last=2),dict(first=3,last=4)])
        self.assertEqual(voice.verify_route(v,plan),voice.verify_music(v))
        plan['route'][1]['first']=1
        with self.assertRaises(ValueError):
            voice.verify_route(v,plan)

    def test_three_scores_cues_and_ties(self):
        v = original(note(0,1680,480,0),note(1,2880,confidence=.95))
        v['unpitched_lyric_cues']=[dict(tick=0,character_index=2)]
        v = voice.derive(v,measures(v),{})
        guitar = reference_vocal(v,dict(instrumental_expression=dict(settings=dict(suppress_unlyric_reference_notes=True))))
        piano = dict(v,events=piano_v2_notation.vocal_events(SimpleNamespace(accepted_vocal_project=v)))
        self.assertEqual(voice.verify_music(v,guitar,piano),v[voice.KEY]['record']['music_digest'])
        for k,value in [('pitch_midi',65),('grace',True),('ties',[]),('lyric_index',None),('start_tick',1)]:
            bad = deepcopy(piano)
            bad['events'][0][k]=value
            with self.assertRaises(ValueError):
                voice.verify_music(v,guitar,bad)
        with self.assertRaises(ValueError):
            voice.verify_music(v,dict(piano,unpitched_lyric_cues=[]))


def event(i,t,p=60,**extra):
    return dict(dict(id=i,start_tick=t,end_tick=t+240,start_us=round(t/960*1e6),
                     end_us=round((t+240)/960*1e6),pitch=p,family='guitar',views=['acc_mid','other_mid'],
                     rise_db=12,contrast_db=6,level_db=-25,band_db=-34,sustain_db=-40),**extra)


class Planning(TestCase):
    def test_empty_and_same_source_weight(self):
        self.assertIsNone(shared.core([])['routes']['piano']['coverage'])
        row = shared.core([event(1,0),event(2,0),event(3,480,48),event(4,960,40,family='bass')])
        self.assertEqual(len(row['core']),3)
        self.assertEqual(row['routes']['guitar']['core_weight'],6)
        self.assertEqual(row['routes']['guitar']['mode'],'original_mirror')
        self.assertEqual(row['routes']['piano']['mode'],'cross_adapt')
        self.assertEqual(shared.core([event(1,0),event(2,240),event(3,480,family='piano')])
                         ['routes']['guitar']['mode'],'original_plus_lead')

    def test_wind_weak_pickup_ringout_and_late_attack(self):
        v = original()
        rows = [event(0,0,contrast_db=.7),event(1,1920,contrast_db=1.2),event(2,3720,band_db=-81,
                level_db=-70,end_tick=5460),event(3,6000,50,level_db=-68,band_db=-79)]
        attacks = list(shared._attacks(rows,[]))
        self.assertEqual([r['id'] for r in attacks],[2,3])
        timeline = shared._timeline(SongClock(v),attacks)
        self.assertTrue(shared.allowed(timeline,3720))
        self.assertTrue(shared.allowed(timeline,6000))
        for t in (0,1920,4320,5040):
            g = dict(notes=[dict(id='a',start_tick=t,end_tick=t+120)],attack_events=[dict(start_tick=t)])
            shared.filter_guitar(g,timeline)
            self.assertEqual((g['notes'],g['attack_events']),([],[]))
            for role in ('bass','inner','melody','strum'):
                self.assertFalse(shared.piano_allowed(dict(timeline_v38=timeline),dict(on_tick=t,voice_role=role)))

    def test_stable_legato_and_multi_string_low_rise(self):
        v = original()
        rows = [event(i,t,p,rise_db=rise) for i,(t,p,rise) in enumerate(
            [(0,48,1.),(10,52,2.),(40,55,.1),(960,60,1.),(2400,63,1.),(3360,67,.2)])]
        rows[-1].update(family='piano',views=['acc_mid'])
        peaks = [v37.peak(3360)]
        good = list(shared._attacks(rows,peaks))
        self.assertEqual(len(good),6)
        windows = shared._timeline(SongClock(v),good,peaks)
        self.assertTrue(all(shared.allowed(windows,t) for t in range(0,3480,120)))
        self.assertFalse(shared.allowed(windows,3600))
        self.assertFalse(list(shared._attacks([dict(rows[0],contrast_db=.2)],peaks)))
        raw = dict(allowed_onset_intervals=[],texture_onset_intervals=[],
                   rest_intervals=[dict(start_tick=240,end_tick=360)],
                   ringout_intervals=[dict(start_tick=480,end_tick=600)])
        ir = dict(sections=[dict(kind='intro',section_id='first',start_tick=0,end_tick=4000)])
        plan = dict(gate=windows,attacks=[n['id'] for n in good],digest='test')
        gate = shared.combine(raw,dict(plan=plan,observations=dict(events=rows)),SongClock(v),ir)
        self.assertFalse(shared.allowed(gate['timeline_v38'],240))
        self.assertFalse(shared.allowed(gate['timeline_v38'],480))

    def test_strong_sustained_wordless_beat_threshold(self):
        v = original()
        section = dict(kind='interlude',start_tick=0,end_tick=7680)
        row = dict(kind='wordless_vocal',strong=True,relative_db=-4.,start_tick=1920,end_tick=2640)
        result = shared.effective_sections([section],[row],SongClock(v),[])
        self.assertEqual([r['kind'] for r in result],['interlude','vocal','interlude'])
        self.assertEqual([r['start_tick'] for r in result],[0,1920,2640])
        for changed in (dict(row,strong=False),dict(row,end_tick=2520),dict(row,relative_db=-28.)):
            parts = shared.effective_sections([section],[changed],SongClock(v),[])
            self.assertEqual([r['kind'] for r in parts],['interlude'])

    def test_verified_cadence_head_only(self):
        v = voice.derive(original(),{},{})
        windows = [dict(start_tick=1920+i*480,start_seconds=2+i*.5,accompaniment_rms=x,
                        harmonic_rms=x*.98,drum_ratio=.01) for i,x in enumerate((.14,.115,.081,.047))]
        s = dict(sections=[dict(kind='vocal',start_tick=0,end_tick=7680)],harmony_windows=windows)
        spec = dict(events=[event(0,1440,48),event(1,1440,55),event(2,1680,60),event(3,3840,60)])
        peak = v37.peak(1890,prominence=1.28,reexcitation=1.03)
        plan = shared.build(v,s,spec,dict(peaks=[peak]))
        self.assertEqual([n['start_tick'] for n in plan['cadence_heads']],[1920])
        self.assertTrue(shared.allowed(plan['gate'],1940))
        self.assertFalse(any(shared.allowed(plan['gate'],t) for t in range(2040,3840,120)))
        for bad in ([],[dict(peak,drum_ratio=3)],[dict(peak,reexcitation=.5)]):
            self.assertFalse(shared.allowed(shared.build(v,s,spec,dict(peaks=bad))['gate'],1920))
        s['terminal_decay_constraint']=dict(observation=dict(status='supported',start_seconds=2.))
        self.assertFalse(shared.allowed(shared.build(v,s,spec,dict(peaks=[peak]))['gate'],1920))

    def test_cqt_only_opens_outro_and_respects_terminal_decay(self):
        v = voice.derive(original(),{},{})
        clock = SongClock(v)
        textures = [dict(measure=i,source='other',attacks=[dict(tick=t,strength=.065,
             pitches=[dict(pitch_midi=64,weight=.016,sustain_weight=.06,relative_weight=1)])])
             for i,t in ((1,480),(3,4800),(4,6720))]
        sections = [dict(kind='intro',start_tick=0,end_tick=3840),dict(kind='outro',start_tick=3840,end_tick=7680)]
        s = dict(sections=sections,measure_textures=textures)
        plan = shared.build(v,s,dict(events=[]),dict(peaks=[]))
        self.assertFalse(shared.allowed(plan['gate'],480))
        self.assertEqual(len(plan['tail_attacks']),2)
        ir = dict(sections=[dict(sections[-1],section_id='out',section_status='analyzed_empty')])
        gate = shared.combine({},dict(plan=plan,observations=dict(events=[])),clock,ir)
        self.assertEqual(gate['section_activity_v38']['out']['texture_refs'],[[3,0],[4,0]])
        self.assertTrue(policy.active(ir,[],gate,'out',6720))
        s['terminal_decay_constraint'] = dict(observation=dict(start_seconds=6.,status='supported'))
        limited = shared.build(v,s,dict(events=[]),dict(peaks=[]))
        self.assertFalse(shared.allowed(limited['gate'],6720))

    def test_playable_octave_and_seconds_based_shift(self):
        from instrumental_fingerstyle_v2 import plan_positions
        v = original()
        v['timing']['knots'] = [dict(quarter=0,seconds=0.),dict(quarter=24,seconds=18.24)]
        clock = SongClock(v)
        config = dict(capo_fret=3,maximum_position_change_frets_per_second=24)
        groups = [dict(tick=t,rows=[dict(event(i,t,p),end_tick=t+120,band_db=-45 if p==79 else -27)
                      for i,p in enumerate(pitches)],capo=3,chord=dict(frets={'4':3,'1':0,'6':1}))
                  for t,pitches in [(8880,[56]),(9000,[67,79]),(9120,[44])]]
        self.assertEqual([r['pitch'] for r in right._without_overtones(groups[1],1)],[67])
        for db in (-45,-20):
            groups[1]['rows'][1]['band_db']=db
            path = right.solve_phrase(groups,clock,config)
            self.assertEqual([s for _,s,_ in path],[((4,3),),((1,0),),((6,1),)])
            fixed = [dict(id=str(q['tick'])+'_'+str(s),string=s,fret=f,start_tick=q['tick'],end_tick=q['tick']+120)
                     for q,shape,_ in path for s,f in shape]
            hands = plan_positions(dict(configuration=config),clock,fixed,[],[])
            for a,b in zip(hands,hands[1:]):
                self.assertLessEqual(abs(b['position']-a['position']),24*(clock.seconds(b['tick'])-clock.seconds(a['tick'])))
        # 间距足够时真正的高八度仍可弹出。
        slow = [groups[0],dict(groups[1],tick=9840,rows=[dict(n,end_tick=9960) for n in groups[1]['rows']])]
        self.assertEqual(len(right.solve_phrase(slow,clock,config)[-1][1]),2)

    def test_simultaneous_five_fret_span_cannot_release_its_own_bass(self):
        v = original()
        clock = SongClock(v)
        rows = [event(i,480,pitch) for i,pitch in enumerate((60,72,79))]
        group = dict(start_tick=0,end_tick=1920,measure=1,style='picking',leader='guitar',
                     routes=dict(guitar=dict(mode='original_mirror')))
        plan = dict(gate=[dict(start_tick=0,end_tick=1920,state='active')],bars=[group],
                    attacks=[0,1,2],repeated_support=[])
        guitar = dict(notes=[],configuration=dict(capo_fret=3))
        harmony = dict(measures=[dict(events=[dict(at=0,end_at=1920,frets={'4':7,'2':10,'1':12})])])
        p = dict(accepted_vocal_project=v,harmony_v2=harmony,arrangements=dict(guitar=guitar),
                 accompaniment_v38=dict(plan=plan,observations=dict(events=rows)))
        actions,notes = right._play(p,dict(bar_assignments=[]),[[0,1920]])
        self.assertEqual([n['fret'] for n in notes],[7,10,12])
        self.assertEqual([n['end_tick'] for n in notes],[720,720,720])
        from instrumental_fingerstyle_v2 import plan_positions
        self.assertTrue(plan_positions(guitar,clock,notes,[],[]))

    def test_slow_sweeps_power_chords_and_continuity(self):
        slow = dict(valid=True,rms=.03,guitar_share=.76,mix_guitar_share=.53,chord_match=.84,r2=.65,r3=.50,
                    ge2=2,ge3=2,slots=[0,960],onsets=[0,960],strong_drums=False)
        self.assertEqual(right.admission(slow,False,.4),'slow_sweeps')
        self.assertEqual(right.admission(dict(slow,ge3=1),True,.4),'adjacent_sweep')
        power = dict(slow,rms=.42,strong_drums=True,r2=.29,r3=.0,ge3=0,onsets=[32,495,897])
        self.assertEqual(right.admission(power,True,.4),'power_chords')
        self.assertIsNone(right.admission(power,False,.4))
        for stop in (None,'ambient_rest','ringout'):
            bars = [dict(measure=i,start_tick=t,end_tick=t+1920,ranges=[[t,t+1920]],
                         pattern_id='base',realization_kind='template') for i,t in enumerate([0,5760,7680],1)]
            gate = [] if not stop else [dict(state=stop,start_tick=2400,end_tick=2880)]
            middle = dict(power,rms=.39)
            stats = {1:dict(slow,rms=.4),2:middle,3:dict(middle,ge2=0,slots=[],onsets=[])}
            right.smooth(bars,stats,dict(gate=gate,bars=[]))
            self.assertEqual(bars[1]['realization_kind'],'template' if stop else 'transcribed_strum')
        weak = dict(slow,r2=.1,r3=0,ge2=0,ge3=0,onsets=[])
        for kind in ('source_picking','transcribed_strum'):
            bars = [dict(measure=i,start_tick=t,end_tick=t+1920,ranges=[[t,t+1920]],
                         pattern_id='base',realization_kind='template') for i,t in enumerate([0,1920,3840],1)]
            routes = [dict(start_tick=b['start_tick'],style='other' if i==1 else 'picking',leader='guitar',
                           routes=dict(guitar=dict(mode='original_mirror'))) for i,b in enumerate(bars)]
            outer = weak if kind=='source_picking' else slow
            right.smooth(bars,{1:outer,2:weak,3:outer},dict(gate=[],bars=routes))
            self.assertEqual(bars[1]['realization_kind'],kind)

    def test_strum_delayed_strings(self):
        g = dict(notes=[dict(id='a',start_tick=0,end_tick=240)],attack_events=[dict(start_tick=0)],
                 default_pattern_actions=[dict(kind='strum',start_tick=0,strings=[6,5,4])])
        shared.filter_guitar(g,[dict(state='active',start_tick=0,end_tick=8),
                                dict(state='ringout',start_tick=8,end_tick=240)])
        self.assertFalse(g['notes'] or g['default_pattern_actions'])

    def test_picking_continuity_color_and_local_recovery(self):
        v = original(note(1,0,480,0),note(2,2400,240,confidence=.9))
        v = voice.derive(v,measures(v),{})
        rows = [event(i,i*480,p) for i,p in enumerate((48,55,61,55)*2)]
        rows[6].update(rise_db=2.5,views=['other_mid'])
        spec = dict(events=rows)
        plan = shared.build(v,dict(sections=[]),spec,dict(peaks=[]))
        self.assertEqual(plan['halves'][0]['phrase_id'],plan['halves'][2]['phrase_id'])
        selected = list(right.recover(rows,set(plan['attacks']),plan['bars']))
        self.assertTrue(selected[6]['recovered'])
        groups = [dict(tick=r['tick'],rows=[r],capo=0,chord=dict(frets={'5':3,'3':0,'2':1})) for r in selected]
        result = right.solve_phrase(groups)
        self.assertEqual([b for _,b,_ in result[:4]],[b for _,b,_ in result[4:]])
        self.assertEqual([r['pitch'] for r in selected],[48,55,61,55]*2)
        rows[6]['rise_db'] = -1
        self.assertEqual(len(list(right.recover(rows,set(plan['attacks']),plan['bars']))),7)

    def test_soft_strum_entry_and_power_continuation(self):
        r = dict(valid=True,rms=.02,guitar_share=.9,mix_guitar_share=.8,chord_match=.8,r2=.9,r3=.7,
                 ge2=5,ge3=4,slots=[0,480,960],onsets=[0,480,960],strong_drums=False)
        for changes in [dict(rms=.001),dict(strong_drums=True),dict(mix_guitar_share=.65)]:
            self.assertEqual(right.admission(dict(r,**changes),False,.5),'clear_clusters')
        power = dict(r,rms=.6,ge3=0,r3=0.)
        self.assertIsNone(right.admission(power,False,.5))
        self.assertEqual(right.admission(power,True,.5),'power_chords')
        for changes in [dict(rms=.01),dict(guitar_share=.1),dict(slots=[]),dict(chord_match=.2)]:
            self.assertIsNone(right.admission(dict(power,**changes),True,.5))

    def test_short_interlude_atomic_handoff(self):
        p,s,ir,gate,g,bars,clock,chords,fixed,full,spans,handoff = v37.ShortInterlude().fixture()
        g['default_right_hand_plan']['policy_version']='v2.4'
        audit,actions,_ = pure.plan(p['shared_analysis'],ir,gate,g,bars,clock,chords,[(0,2880),(4464,7680)],
                                  handoff.manual,[],fixed,strum_evidence=full,transitions=handoff)
        self.assertEqual(audit['pure_strum_policy_version'],4)
        self.assertEqual([a['start_tick'] for a in actions],[2760,2880,3000,3120,3360,3600,3720,3840,4320])
        removed = []
        handoff.commit(fixed,removed)
        self.assertEqual({n['id'] for n in removed},{'auto','pair','stray'})

    def test_sustained_pad_does_not_exclude_short_strums(self):
        p,s,ir,gate,g,bars,clock,*_ = v37.ShortInterlude().fixture()
        g['default_right_hand_plan']['policy_version']='v2.4'
        ir['lead_voice']=[]
        for n in ir['inner_voices']:
            if n['family']!='guitar':
                n['end_seconds']=n['start_seconds']+.55
        row = dict(reasons=['non_guitar'],metrics=dict(measure_count=2,share_ge2=.9,chord_match=.86,
                   guitar_share=.56,chord_clusters=8,lead_step_rate=.1,stereo_separated=False))
        pure.refine(row,s,ir,g,clock,[],[],[],gate)
        self.assertEqual(row['continuation'],'continuous')
        row['reasons']=['non_guitar']
        ir['inner_voices'][0].update(family='piano')
        pure.refine(row,s,ir,g,clock,[],[],[],gate)
        self.assertEqual(row['reasons'],['non_guitar'])

    def test_dense_pad_needs_two_neighbors_flux_and_energy(self):
        p,s,ir,gate,g,bars,clock,chords,_,full,*_ = v37.ShortInterlude().fixture('guitar')
        g['default_right_hand_plan']['policy_version']='v2.4'
        slots = v37.solver.project(full,clock)
        ir['lead_voice']=[]
        for share in (.28,.42):
            for case in ('valid','no_peak','quiet','stop','one_side','too_long','low_share'):
                row = dict(reasons=['non_guitar'],metrics=dict(measure_count=2,share_ge2=.9,chord_match=.84,
                           guitar_share=share if case!='low_share' else .2,chord_clusters=8,lead_step_rate=0.,
                           stereo_separated=True))
                gates=deepcopy(gate)
                local=deepcopy(slots)
                guitar=deepcopy(g)
                if case=='one_side':
                    guitar['default_right_hand_plan']['bar_assignments'].pop()
                if case=='stop':
                    gates['ringout_intervals']=[dict(start_tick=2880,end_tick=3360)]
                for t,r in local.items():
                    if s['start_tick']<=t<s['end_tick']:
                        if case=='quiet':
                            for _,peak in r['peaks']:
                                peak['raw_energy']*=.05
                        if case=='no_peak':
                            r['peaks']=[]
                span=dict(s,end_tick=6600) if case=='too_long' else s
                pure.refine(row,span,ir,guitar,clock,[],[],[],gates,slots=local,bars=bars,chords=chords)
                self.assertEqual(not row['reasons'],case=='valid',(case,share))

    def test_partial_sweep_keeps_the_independent_response(self):
        p,s,ir,gate,g,bars,clock,chords,fixed,full,spans,handoff = v37.ShortInterlude().fixture('guitar')
        g['default_right_hand_plan']['policy_version']='v2.4'
        solo = ir['lead_voice'][3]
        solo.update(family='piano',rescue_verified=True)
        lead = dict(id='fill',start_tick=3120,end_tick=3240,polyphonic_event_id=solo['event_id'],
                    pitch_midi=solo['pitch_midi'],string=2,fret=3)
        audit,actions,played = pure.plan(p['shared_analysis'],ir,gate,g,bars,clock,chords,
             [(0,2880),(4464,7680)],handoff.manual,[lead],fixed,strum_evidence=full,transitions=handoff)
        section, = audit['pure_strum_sections']
        self.assertEqual(section['fill_ids'],['fill'])
        self.assertEqual(section['fill_refs'],[solo['event_id']])
        self.assertFalse(any(n['id']=='fill' for n in section['replaced_by_pure_strum']))
        self.assertTrue(actions[0]['start_tick']<3120<actions[-1]['start_tick'])
        self.assertFalse(any(n['start_tick']<3240 and n['end_tick']>3120 for n in played))

    def test_tail_is_evaluated_separately_from_empty_lead(self):
        clock = SongClock(original())
        tail = dict(section_id='tail',start_tick=5760,end_tick=7680,kind='outro',section_status='analyzed_empty')
        raw = dict(allowed_onset_intervals=[],rest_intervals=[],texture_onset_intervals=[],ringout_intervals=[],
                   lead_opened_intervals=[])
        rows = [event(0,6000,48),event(1,6240,61)]
        plan = dict(gate=shared._timeline(clock,rows),attacks=[0,1],digest='plan')
        packet = dict(plan=plan,observations=dict(events=rows))
        ir = dict(sections=[tail])
        gate = shared.combine(raw,packet,clock,ir)
        self.assertEqual(gate['section_activity_v38']['tail']['status'],'analyzed_active')
        self.assertEqual(gate['section_activity_v38']['tail']['attacks'],[0,1])
        self.assertTrue(policy.active(ir,[],gate,'tail',6000))
        self.assertFalse(policy.active(ir,[],gate,'tail',7200))
        self.assertEqual(tail['section_status'],'analyzed_empty')

    def test_short_breath_and_fill(self):
        p,s,ir,gate,g,bars,clock,*_ = v37.ShortInterlude().fixture()
        row = dict(reasons=['low_block'],metrics=dict(measure_count=2,share_ge2=.9,chord_match=.9,
                   guitar_share=.75,chord_clusters=8,lead_step_rate=.1,stereo_separated=False))
        ir['lead_voice'] = []
        pure.refine(row,s,ir,g,clock,[],[],[],gate)
        self.assertEqual(row['continuation'],'continuous')
        row['reasons']=['independent_lead']
        ir['lead_voice']=[dict(event_id='fill',section_id=s['section_id'],pitch_midi=64,family='piano')]
        lead = dict(id='solo',start_tick=3360,end_tick=3600,polyphonic_event_id='fill')
        blocked = pure.refine(row,s,ir,g,clock,[lead],[],[],gate)
        self.assertEqual(row['fill_ids'],['solo'])
        self.assertEqual(blocked,[(3360,3600)])


class Publication(TestCase):
    def test_promote_candidate_only_with_successful_release(self):
        from pdf_delivery import replace_files, staged_task
        with TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            new = root/'attempt'/'project.json'
            new.parent.mkdir()
            new.write_bytes(b'new')
            old = root/'project.json'
            old.write_bytes(b'old')
            task = root/'task.json'
            digest = sha256(new.read_bytes()).hexdigest()
            original = dict(project_path=str(old),published_project_path=str(old),
                            candidate_sha256=digest,candidate_project_path=str(new),melody_preview='old')
            task.write_text(json.dumps(original),encoding='utf8')
            binding = dict(printed=dict(source_sha256=digest))
            def prepare(folder):
                folder.mkdir()
                return staged_task(folder,root/'release_v33',binding)
            trial = root/'trial'
            change = prepare(trial)
            self.assertEqual(json.loads(task.read_bytes()),original)
            def fail():
                raise ValueError('readback')
            with self.assertRaises(ValueError):
                replace_files(trial,[change],verify=fail)
            self.assertEqual(json.loads(task.read_bytes()),original)
            stage = root/'approved'
            replace_files(stage,[prepare(stage)])
            published = json.loads(task.read_bytes())
            self.assertEqual(published['published_project_path'],str(new))
            self.assertEqual(published['project_path'],str(new))
            self.assertNotIn('candidate_project_path',published)
            self.assertEqual(old.read_bytes(),b'old')


class Protocol(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(self.root),
                                     SMG_YOURMT3_EXPECTED='',SMG_YOURMT3_POLICY='required'))

    def test_explicit_file_and_rearrangement_write_protocol_five(self):
        import worker
        os.environ.pop('SMG_ACCOMPANIMENT_POLICY_VERSION',None)
        explicit,_ = fixtures.generate(self.root,'3.8',intro=True)
        expected = explicit['arrangements']['guitar']
        seed,_ = json.loads(expected['instrumental_voice_replay']['seed'])
        path = self.root/'project.json'
        for action in (None,'generate','rearrange'):
            with self.subTest(action=action),patch.dict(os.environ):
                if action:
                    version = worker.requested_accompaniment_policy(dict(action=action,accompaniment_policy_version='3.8'))
                    self.assertEqual(version,'3.8')
                    os.environ['SMG_ACCOMPANIMENT_POLICY_VERSION'] = version
                os.environ['SMG_ACCOMPANIMENT_POLICY_VERSION'] = '3.8'
                path.write_text(json.dumps(seed),encoding='utf8')
                fixtures.final.finish_generated_file(path,self.root)
                project = json.loads(path.read_bytes())
                fixtures.final.require_project_policy(project,'3.8')
                g = project['arrangements']['guitar']
                replay = g['instrumental_voice_replay']
                proto = replay['performance_protocol']
                self.assertEqual((proto[policy.KEY],proto['version'],proto['default_right_hand_policy_version'],
                                  proto['pure_strum_policy_version'],replay['instrumental_evidence']['voice_policy_version']),
                                 ('3.8',5,'v2.4',4,'3.3'))
                self.assertEqual(fixtures.final._performance_data(g),fixtures.final._performance_data(expected))
                self.assertTrue(fixtures.replay(project)[1]['instrumental_arrangement_replayed'])

    def test_full_picking_wind_stop_and_piano(self):
        from accompaniment_export import write_midi
        from score_audio_delivery import delivery_parts
        from piano_v2_source import _source
        from piano_v2_arrange import arrange_piano_v2
        from piano_v2_pedal import simulate_sounding_spans
        from audit_piano_v2 import gate_errors
        from instrumental_finalization_v2 import finish_generated_guitar
        def finish(p,*args,**kwargs):
            v = original(note(0,480,480,lyric=0),note(1,3600,240,pitch_midi=55),
                         note(2,4800,240,confidence=.93))
            v['lyrics']['characters'][0]['line_index'] = 0
            p['accepted_vocal_project'].update(v)
            p['accepted_vocal_project']['notation']['key']['tonic'] = 'C'
            finish_generated_guitar(p,*args,**kwargs)
        def cache(folder):
            rate = 16000
            samples = np.zeros(rate*8)
            samples[:rate] = np.random.default_rng(38).normal(0,.025,rate)
            notes = [dict(start=.25,end=.50,pitch=48,family='guitar',program=25)]
            for i,pitch in enumerate([48,55,61,55]*8):
                if i<4 or 16<=i<21:
                    continue
                t = np.arange(4000)/rate
                samples[4000*i:4000*i+4000] = .14*np.sin(2*np.pi*440*2**((pitch-69)/12)*t)*np.exp(-5*t)
                notes.append(dict(start=i*.25,end=i*.25+.235,pitch=pitch,family='guitar',program=25))
            sources = {}
            for k,x in [('vocals',samples*.001),('other',samples),('accompaniment',samples)]:
                path = folder/(k+'.wav')
                sf.write(path,np.stack([x,x],axis=1),rate)
                sources[k] = dict(path=str(path),sha256=sha256(path.read_bytes()).hexdigest(),offset_seconds=0.)
            model = obs.poly.cache_policy(sources['other']['sha256'],sources['accompaniment']['sha256'])
            key = obs.poly.cache_key(model)
            payload = dict(binding=model,key=key,schema_version=obs.poly.SCHEMA_VERSION,duration_seconds=8,
                           sample_rate=rate,channels=2,tracks={v:notes for v in obs.poly.VIEWS})
            path = folder/f'ymt3_v1_{key}.json.gz'
            path.write_bytes(gzip.compress(json.dumps(payload).encode(),mtime=0))
            return sources,path
        with patch.object(fixtures,'cache_fixture',cache),patch.object(fixtures.final,'finish_generated_guitar',finish):
            p,_ = fixtures.generate(self.root,'3.8',intro=True)
        self.assertTrue(fixtures.replay(p)[1]['instrumental_arrangement_replayed'])
        g = p['arrangements']['guitar']
        self.assertEqual(p['accepted_vocal_project'][voice.KEY]['record']['removed'],['1'])
        self.assertEqual([n['pitch_midi'] for n in g['notes'] if n['start_tick']<3840],[48,55,61,55]*3)
        track,v,bars = delivery_parts(p)
        midi = self.root/'p.mid'
        write_midi(midi,track,v)
        source = _source('test',deepcopy(p),bars,dict(mode='single'),midi.read_bytes())
        piano = arrange_piano_v2(source)
        for ticks in ([n['start_tick'] for n in track['notes']],[n['on_tick'] for n in piano.notes]):
            self.assertTrue(ticks)
            self.assertFalse(any(t<960 or 3840<=t<5040 for t in ticks))
        self.assertFalse(gate_errors(source,simulate_sounding_spans(piano.notes,piano.pedal,source.clock)))

    def test_wordless_handoff_guitar_piano_and_snapshot(self):
        from instrumental_finalization_v2 import finish_generated_guitar
        from accompaniment_export import write_midi
        from score_audio_delivery import delivery_parts
        from piano_v2_source import _source
        from piano_v2_arrange import arrange_piano_v2
        from piano_v2_stage import _pack_source,unpack
        nominal = [dict(kind='interlude',start_tick=0,end_tick=7680,start_seconds=0.,end_seconds=8.)]
        def finish(p,*args,**kwargs):
            v = original(*[note(i,t,480,confidence=.9) for i,t in enumerate(range(1920,5760,480))])
            v['lyrics']['characters']=[]
            p['accepted_vocal_project'].update(v)
            p['accepted_vocal_project']['notation']['key']['tonic']='C'
            p['shared_analysis']['sections']=deepcopy(nominal)
            for n in p['arrangements']['guitar']['notes']:
                n.update(section='interlude',role='instrumental_melody',source_melody_id=n['id'])
            finish_generated_guitar(p,*args,**kwargs)
        with patch.object(fixtures.final,'finish_generated_guitar',finish):
            p,_=fixtures.generate(self.root,'3.8')
        g=p['arrangements']['guitar']
        evidence=g['instrumental_voice_replay']['instrumental_evidence']
        plan=evidence[shared.KEY]['plan']
        self.assertEqual(p['shared_analysis']['sections'],nominal)
        self.assertEqual([(s['kind'],s['start_tick'],s['end_tick']) for s in plan['effective_sections']],
                         [('interlude',0,1920),('vocal',1920,5760),('interlude',5760,7680)])
        self.assertEqual([r['measure'] for r in g['default_right_hand_plan']['bar_assignments']
                          if r['realization_kind']=='transcribed_strum'],[2,3])
        self.assertEqual({n['section'] for n in g['notes'] if 1920<=n['start_tick']<5760},{'vocal'})
        with patch('soundfile.SoundFile',side_effect=AssertionError):
            self.assertEqual(fixtures.replay(p)[0]['shared_analysis']['sections'],nominal)
        track,v,bars=delivery_parts(p)
        midi=self.root/'test.mid'
        write_midi(midi,track,v)
        self.assertEqual({n['section'] for n in track['notes'] if 1920<=n['start_tick']<5760},{'vocal'})
        source=_source('test',deepcopy(p),bars,dict(mode='single'),midi.read_bytes())
        a=arrange_piano_v2(source)
        self.assertEqual({n['section_id'] for n in a.notes if 1920<=n['on_tick']<5760},{'vocal_001'})
        raw=json.dumps(a.to_dict(),ensure_ascii=False,separators=(',',':')).encode()
        packet=midi.with_suffix('.gz')
        packet.write_bytes(_pack_source(source,a.to_dict(),{},sha256(raw).hexdigest()))
        saved,_ = unpack(packet)
        self.assertEqual([s['start_tick'] for s in saved.sections],[0,5760])
        altered=json.loads(gzip.decompress(packet.read_bytes()))
        altered['sections'][0]['end_tick']=3840
        packet.write_bytes(gzip.compress(json.dumps(altered).encode()))
        with self.assertRaises(ValueError):
            unpack(packet)

    def test_offline_and_tampering(self):
        p,_ = fixtures.generate(self.root,'3.8',intro=True)
        g = p['arrangements']['guitar']
        b = g['instrumental_voice_replay']
        self.assertEqual(b['performance_protocol']['version'],5)
        self.assertEqual(g['default_right_hand_policy_version'],'v2.4')
        self.assertEqual(g['default_right_hand_plan']['version'],2)
        with ExitStack() as stack:
            for path in ('soundfile.SoundFile','polyphonic_ir_v3.load_ymt3_cache','accompaniment_observations_v38.capture',
                         'accompaniment_plan_v38.measure_vocal','instrumental_arrangement_v2.build_entry_gate'):
                stack.enter_context(patch(path,side_effect=AssertionError(path)))
            rebuilt,ok = fixtures.replay(p)
            self.assertTrue(ok['instrumental_arrangement_replayed'])
            self.assertEqual(rebuilt['accepted_vocal_project'],p['accepted_vocal_project'])
            self.assertEqual(json.dumps(rebuilt['arrangements']['guitar']['notes']),json.dumps(g['notes']))
        for key in ('cleanup','plan','shared_gate','observations','gate','protocol','vocal'):
            changed = deepcopy(p)
            replay = changed['arrangements']['guitar']['instrumental_voice_replay']
            ev = replay['instrumental_evidence']
            packet = ev[shared.KEY]
            if key=='gate':
                ev['gate']['rest_intervals'].append({})
            elif key=='shared_gate':
                packet['plan']['gate'][0]['state']='tampered'
            elif key=='protocol':
                replay['performance_protocol']['version']=4
            elif key=='vocal':
                changed['accepted_vocal_project'][voice.KEY]['record']['removed'].append('bad')
            else:
                packet[key]['tampered']=True
            with self.assertRaises(ValueError,msg=key):
                fixtures.replay(changed)

    def test_quiet_no_lyrics_percussive_and_noisy_stems(self):
        base = fixtures.cache_fixture
        for level,drums,noise in ((.16,0.,0.),(1.,.24,.0015),(.7,.12,.002)):
            def perturbed(folder):
                tracks,cache = base(folder)
                path = Path(tracks['other']['path'])
                samples,rate = sf.read(path,always_2d=True)
                rng = np.random.default_rng(8)
                samples = samples*level + rng.normal(0.,noise,samples.shape)
                path2 = folder/'drums.wav'
                t = np.arange(len(samples))/rate
                drum = drums*np.exp(-60*(t%.5))*np.sin(2*np.pi*87*t)
                sf.write(path2,drum,rate)
                tracks['drums'] = dict(path=str(path2),sha256=sha256(path2.read_bytes()).hexdigest(),offset_seconds=0.)
                acc = folder/'acc.wav'
                sf.write(path,samples,rate)
                sf.write(acc,samples+drum[:,None],rate)
                tracks['other']['sha256'] = sha256(path.read_bytes()).hexdigest()
                tracks['vocals'] = dict(tracks['other'])
                tracks['accompaniment'].update(path=str(acc),sha256=sha256(acc.read_bytes()).hexdigest())
                model = obs.poly.cache_policy(tracks['other']['sha256'],tracks['accompaniment']['sha256'])
                key = obs.poly.cache_key(model)
                payload = json.loads(gzip.decompress(cache.read_bytes()))
                payload.update(binding=model,key=key)
                changed = folder/f'ymt3_v1_{key}.json.gz'
                changed.write_bytes(gzip.compress(json.dumps(payload).encode(),mtime=0))
                return tracks,changed
            with self.subTest(level=level,drums=drums,noise=noise),patch.object(fixtures,'cache_fixture',perturbed):
                project,_ = fixtures.generate(self.root,'3.8')
                g = project['arrangements']['guitar']
                self.assertFalse(project['accepted_vocal_project']['quantized_notes'])
                self.assertEqual(g['default_right_hand_plan']['strum_bar_count'],4)
                self.assertEqual([r['start_tick'] for r in g['default_pattern_actions']],list(range(0,7680,480)))
                self.assertTrue(fixtures.replay(project)[1]['instrumental_arrangement_replayed'])

    def test_source_binding_and_double_prepare(self):
        from accompaniment_rebar import validate_vocal_snapshot
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        p,_ = fixtures.generate(self.root,'3.8')
        binding = p['shared_analysis']['input_binding']
        voice_project = p['accepted_vocal_project']
        saved = deepcopy(fixtures.final._performance_data(p['arrangements']['guitar']))
        with (patch('soundfile.SoundFile',side_effect=AssertionError),
              patch('accompaniment_rebar.read_json',side_effect=AssertionError)):
            self.assertTrue(validate_vocal_snapshot(voice_project,binding))
            self.assertFalse(validate_vocal_snapshot(voice_project,dict(binding,vocal_project_sha256='bad')))
            prepare_default_instrumentals(p,source_dir=None)
            self.assertEqual(saved,fixtures.final._performance_data(p['arrangements']['guitar']))

    def test_piano_snapshot(self):
        fixtures.Replay.check_snapshot(self,'3.8')
        from piano_v2_stage import unpack
        path = self.root/'piano.json.gz'
        packet = json.loads(gzip.decompress(path.read_bytes()))
        packet[shared.KEY]['plan']['bars'][0]['routes']['piano']['mode']='bad'
        path.write_bytes(gzip.compress(json.dumps(packet).encode()))
        with self.assertRaises(ValueError):
            unpack(path)

    def test_rebar_without_media(self):
        p,_ = fixtures.generate(self.root,'3.8',intro=True)
        before = deepcopy(p['accepted_vocal_project']['timing'])
        raw = json.dumps(p).encode()
        path = self.root/'project.json'
        path.write_bytes(raw)
        fixtures.rebar(p)
        with patch('soundfile.SoundFile',side_effect=AssertionError),patch('polyphonic_ir_v3.load_ymt3_cache',side_effect=AssertionError):
            fixtures.printing.prepare_default_print(p,self.root,path,sha256(raw).hexdigest(),self.root/'route',{},
                                                    before['measure_timeline'],before,True,None)
            self.assertTrue(fixtures.replay(p)[1]['instrumental_arrangement_replayed'])
            self.assertEqual(len(p['accepted_vocal_project']['timing']['measure_timeline']),5)
