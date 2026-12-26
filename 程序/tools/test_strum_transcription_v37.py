"""伴奏 3.7 逐声转录、边界、离线发布和历史隔离的独立回归。"""
from contextlib import ExitStack
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np
import accompaniment_policy as policy
from accompaniment_analysis import SongClock
from default_guitar_realization import apply_default_right_hand
from guitar_pattern_performance import performance_notes,strum_sustain_spans
from guitar_performance_actions import effective_actions,performance_measure_signature
from harmony_v2_guitar import _digest
import instrumental_arrangement_v2 as arrangement
from instrumental_rhythm_v2 import _verify_final_attacks
import piano_v2_arrange as piano
from piano_v2_source import _digest as piano_digest
from piano_v2_stage import action_rows,verify_strum_snapshot
from score_audio_delivery import guitar_buffer
import strum_effective_gate as gates
import strum_transcription_evidence as evidence
import strum_transcription_solver as solver
import test_default_guitar_strum_replay as fixtures
from test_instrumental_pure_strum import example
from test_instrumental_v2 import span
import test_vocal_guitar_strum_evidence as vf

RHYTHM = [0,480,840,960,1080,1200,1440,1680,1800]


def record(p,notes,peaks=()):
    shared = p['shared_analysis']
    if 'input_binding' not in shared:
        shared['input_binding'] = vf.song()['shared_analysis']['input_binding']
    sources = shared['input_binding']['sources']
    payload = dict(key=evidence.poly.cache_key(evidence.vocal._model(sources)),cache_sha256='c'*64)
    end = p['accepted_vocal_project']['statistics']['total_ticks']
    return evidence.pack_evidence(shared,sources,payload,dict(start_us=0,end_us=round(end/960*1e6)),
                                  [dict(n,end=n['start']+.16) for n in notes],peaks)


def peak(t,**options):
    return dict(dict(time_us=round(t/960*1e6),raw_flux=1.,raw_energy=.1,
                     strength=4.,prominence=3.,high_minus_low_us=0,
                     high_low_ratio=1.,drum_ratio=.1,pan=0.,decay=.7,reexcitation=2.,acc_strength=2.),**options)


def build(ticks=RHYTHM,mutate=None):
    p,gate,m = example(ticks=ticks)
    p['harmony_v2']['version'] = 2
    notes = [vf.onset(t+j*6,pitch) for t in ticks for j,pitch in enumerate(
             (64,60,55) if t in (840,1080,1800) else (48,52,55))]
    if mutate:
        mutate(p,gate,m)
    rec,_ = record(p,notes)
    m['polyphonic_ir'].update(voice_policy_version='3.3',motif_voices=[])
    p['arrangements']['guitar'].update(default_pattern_actions=[],default_right_hand_policy_version='v2.3')
    with (patch.object(arrangement,'build_entry_gate',return_value=gate),
          patch.object(arrangement,'extract_melody',return_value=m)):
        r = arrangement.rebuild_instrumentals_v2(p,accompaniment_policy_version='3.7',strum_evidence=rec)
    return p,r


class Transcription(TestCase):
    def test_version_isolation(self):
        self.assertEqual(policy.performance_protocol_for('3.7'),4)
        self.assertEqual([policy.pure_strum_module(i).VERSION for i in (1,2,3,4)],[1,2,3,4])
        for value in (0,5,True,'3',2.0):
            with self.assertRaises(ValueError):
                policy.pure_strum_module(value)
        self.assertTrue(all(policy.uses_transcribed_strum(v) for v in ('v2.3','3.7')))
        self.assertFalse(policy.uses_transcribed_strum('3.6'))
        fixtures.printing.verify_strum_code()

    def test_full_family_and_slow_cluster(self):
        p = vf.song()
        rows = [vf.onset(t,pitch) for t,pitch in [(0,48),(30,52),(58,55),(120,48)]]
        rows += [vf.onset(0,61,f) for f in ('piano','strings_ensemble')]
        full,old = record(p,rows)
        self.assertEqual(old,vf.packed(p,rows))
        notes = list(evidence.events(full))
        self.assertEqual([len(g) for g in solver.clusters(notes,SongClock(p['accepted_vocal_project']))],[3,1])
        self.assertEqual({n['family'] for n in notes},{'piano','guitar','strings_ensemble'})
        self.assertTrue(all(len(n['views'])==4 and n['end_us']>n['start_us'] for n in notes))
        for k,v in [('event_count',4),('events',''),('config_digest','a'*64),('cache_sha256','f'*64)]:
            broken = dict(full,**{k:v})
            broken['digest'] = _digest({k:v for k,v in broken.items() if k!='digest'})
            with self.assertRaises(ValueError):
                evidence.validate_evidence(broken,p['shared_analysis'],old)

    def test_continuous_grid_and_independent_verification(self):
        p,r = build()
        g = p['arrangements']['guitar']
        with patch('instrumental_pure_strum.verify',side_effect=AssertionError):
            _verify_final_attacks(p,r)
            from verify_instrumental_pure_strum import verify_actions
            self.assertEqual(len(verify_actions(p)),9)
        self.assertEqual(r['pure_strum_sections'][0]['coverage'],1.)
        actions = g['default_pattern_actions']
        self.assertEqual([e['start_tick'] for e in actions],RHYTHM)
        self.assertEqual([e['action_span_ticks'] for e in actions],[480,360,120,120,120,240,240,120,120])
        played = {n['id']:n for n in performance_notes(g)}
        logical = {n['id']:n for n in g['notes']}
        self.assertEqual([e['token'] for e in actions],['DA','DA','UH','DA','UH','DA','DA','DA','UH'])
        for a in actions:
            self.assertGreaterEqual(a['direction_margin'],0)
            for s,i in zip(a['strings'],a['note_ids']):
                offset = 4*abs(s-a['strings'][0])
                self.assertEqual(logical[i]['start_tick'],a['start_tick'])
                self.assertGreaterEqual(logical[i]['end_tick']-a['start_tick'],120)
                self.assertEqual(played[i]['start_tick'],a['start_tick']+offset)
                self.assertGreaterEqual(played[i]['end_tick']-played[i]['start_tick'],120-offset)
        self.assertEqual(logical['inst_strum_480_5']['end_tick'],960)
        with patch.dict(logical['inst_strum_480_5'],end_tick=961),self.assertRaises(ValueError):
            _verify_final_attacks(p,r)
        with patch.dict(actions[2],action_span_ticks=119),self.assertRaises(ValueError):
            _verify_final_attacks(p,r)

    def test_gate_microseconds_and_veto(self):
        clock = SongClock(example()[0]['accepted_vocal_project'])
        edge = .509252
        tail = dict(span(240,489),end_seconds=edge)
        window = dict(span(489,1920),start_seconds=edge)
        g = dict(allowed_onset_intervals=[window],texture_onset_intervals=[dict(window)],
                 ringout_intervals=[tail],rest_intervals=[])
        e = dict(section_id='intro1',id='a',pattern_id='INST_PURE_STRUM',source_scope='instrumental',
                 realization_kind='transcribed_strum',evidence_refs=['peak/2'],strings=[5,4,3,2,1],start_tick=480)
        for d in (9252,14999,15000):
            e['source_onset_us'] = 500000+d
            data = gates.derive(g,[e],clock)
            self.assertEqual(data['gate_adjustments'][0]['shift_us'],d)
            self.assertEqual(data['original_gate']['ringout_intervals'][0]['end_tick'],489)
            self.assertTrue(gates.allowed(gates.validate(data),'intro1',480))
        with self.assertRaises(ValueError):
            gates.derive(g,[dict(e,source_onset_us=515001)],clock)
        for k in gates.VETO:
            with self.assertRaises(ValueError):
                gates.derive(dict(g,**{k:[span(483,486)]}),[e],clock)
        for kw in (dict(boundaries=[484]),dict(protected=[(490,498)])):
            with self.assertRaises(ValueError):
                gates.derive(g,[e],clock,**kw)
        for wrong in (dict(texture_onset_intervals=[]),dict(ringout_intervals=[]),
                      dict(allowed_onset_intervals=[dict(window,section_id='different')])):
            with self.assertRaises(ValueError):
                gates.derive(dict(g,**wrong),[e],clock)
        with self.assertRaises(ValueError):
            gates.derive(g,[dict(e,pattern_id='TRANSCRIBED_STRUM')],clock)

    def test_actual_attack_at_edge(self):
        def edge(p,g,m):
            s = .509252
            g['ringout_intervals'] = [dict(span(240,489),end_seconds=s)]
            for k in gates.WINDOWS:
                g[k] = [span(0,240),dict(span(489,1920),start_seconds=s)]
            p['shared_analysis']['measure_textures'][0]['attacks'] = [dict(seconds=s,strength=2)]
        p,r = build(mutate=edge)
        _verify_final_attacks(p,r)
        self.assertEqual(r['gate_adjustments'][0]['shift_us'],9252)
        self.assertEqual(r['ringout_intervals'][0]['end_tick'],480)
        self.assertEqual(r['replay']['evidence']['gate'],r['effective_gate'])

    def test_stop_fill_and_local_noise(self):
        p = vf.song(6)
        ticks = [0,480,840,960,1080,1200,1440,1680,1800]
        peaks = []
        for i in range(6):
            for t in ticks:
                if i==5 and t>=960:
                    continue
                peaks.append(peak(i*1920+t,**(dict(prominence=1.,reexcitation=1.) if i in (1,2) and t==840 else {})))
        peaks += [peak(720,prominence=1.),peak(1920+720,reexcitation=.6),
                  peak(3*1920+720,drum_ratio=12.,reexcitation=1.),peak(4*1920+120),peak(4*1920+240)]
        rec,_ = record(p,[],peaks)
        clock = SongClock(p['accepted_vocal_project'])
        windows = [(dict(b,measure=i,meter='4/4'),[(b['start_tick'],b['end_tick'],b['events'][0])])
                   for i,b in enumerate(p['harmony_v2']['measures'],1)]
        actions,_,_ = solver.solve(windows,solver.project(rec,clock),clock)
        positions = {e['start_tick']:e for e in actions}
        self.assertFalse(any(t%1920==720 or t>=5*1920+960 for t in positions))
        self.assertEqual([positions[i*1920+840]['evidence_tier'] for i in (1,2)],['local','local'])
        self.assertTrue(all(4*1920+t in positions for t in (0,120,240)))
        self.assertNotIn(120,positions)

    def test_direction_and_physical_tempo(self):
        clock = SongClock(example()[0]['accepted_vocal_project'])
        chord = example()[0]['harmony_v2']['measures'][0]['events'][0]
        rows = [dict(tick=t,notes=[],peak={},chord=chord,tier='confirmed') for t in (0,120,240,480,720)]
        solver.directions(rows,clock)
        self.assertEqual([r['decision']['direction'] for r in rows],['down','up','down','down','down'])
        self.assertGreater(solver.motion_score('down','down',240,60000/87/2),
                           solver.motion_score('down','down',240,60000/180/2))
        for sign in (1,-1):
            rows[0].update(peak=peak(0,high_minus_low_us=sign*22000))
            solver.directions(rows[:1],clock)
            self.assertEqual(rows[0]['decision']['direction'],'down')
            self.assertEqual(rows[0]['decision']['direction_source'],'hand_motion')
            self.assertEqual(rows[0]['decision']['acoustic_score'],0.)
        rows[0].update(notes=[dict(start_us=10000*i,pitch=p) for i,p in enumerate((64,60,55))],peak={})
        solver.directions(rows[:1],clock)
        self.assertEqual(rows[0]['decision']['direction_source'],'pitch_order')
        self.assertEqual(rows[0]['decision']['strings'],[1,2,3])

    def test_syncopation_and_meters(self):
        for meter,limit in [('3/4',1440),('6/8',1440),('2/4',960)]:
            p = vf.song(1,meter=tuple(map(int,meter.split('/'))))
            b = p['harmony_v2']['measures'][0]
            beat = 720 if meter=='6/8' else 480
            rec,_ = record(p,[],[peak(beat-120),peak(beat+120)])
            clock = SongClock(p['accepted_vocal_project'])
            actions,notes,_ = solver.solve([(dict(b,measure=1,meter=meter),[(0,limit,b['events'][0])])],
                                           solver.project(rec,clock),clock)
            self.assertEqual([e['start_tick'] for e in actions],[beat-120,beat+120])
            g = dict(notes=notes,default_pattern_actions=actions)
            self.assertEqual(actions[0]['action_span_ticks'],240)
            self.assertEqual(strum_sustain_spans(g,0,limit)[0]['start_tick'],beat)
            self.assertEqual(strum_sustain_spans(g,0,limit)[0]['end_tick'],beat+120)

    def test_cross_hand_release_and_snapshot(self):
        clock = SongClock(example()[0]['accepted_vocal_project'])
        notes = [dict(pitch_midi=60,hand=h,on_tick=t,key_up_tick=t+120,sweep='down')
                 for t,h in ((0,'left'),(120,'right'),(240,'left'))]
        piano.release_physical_keys(notes,clock)
        for n in notes[:2]:
            self.assertGreater(n['key_up_tick'],n['on_tick'])
            self.assertGreaterEqual(clock.seconds(n['on_tick']+120)-clock.seconds(n['key_up_tick']),.040)
        p,r = build()
        groups = r['strum_groups']
        binding = dict(accompaniment_policy_version='3.7',effective_gate_digest=r['effective_gate_digest'],
                       gate_adjustments_digest=r['gate_adjustments_digest'],strum_actions_digest=piano_digest(action_rows(groups)))
        keys = [dict(hand='right',voice_role='strum',source_id=e['id'],on_tick=e['start_tick'],sweep=e['direction'],
                     written_end_tick=e['start_tick']+e['action_span_ticks'],
                     **{k:e[k] for k in ('section_id','chord_id','action_span_ticks','effective_gate_digest')}) for e in groups]
        verify_strum_snapshot(binding,r,groups,keys,r)
        for key in ('section_id','source_id','on_tick','action_span_ticks','sweep','chord_id','effective_gate_digest'):
            with patch.dict(keys[0],{key:None}),self.assertRaises(ValueError):
                verify_strum_snapshot(binding,r,groups,keys,r)
        with self.assertRaises(ValueError):
            verify_strum_snapshot(binding,r,groups,keys[1:],r)
        with self.assertRaises(ValueError):
            verify_strum_snapshot(binding,dict(r,gate_adjustments=[{}]),groups,keys)

    def test_audio_tail_only_transcribed(self):
        clock = SongClock(example()[0]['accepted_vocal_project'])
        n = dict(start_tick=0,end_tick=120,string=3,pitch_midi=55,velocity=80,action_kind='strum')
        def render(notes):
            return guitar_buffer(notes,clock,4800,[],9600,0.)
        old = render([n])
        self.assertTrue(np.any(old[1200:1968]))
        self.assertFalse(np.any(old[1968:]))
        current = dict(n,transcribed_strum=True)
        clipped = render([current])
        self.assertTrue(np.any(clipped[1100:1199]))
        self.assertFalse(np.any(clipped[1200:]))
        new = dict(current,start_tick=132,end_tick=240)
        pair = render([current,new])
        self.assertTrue(np.any(pair[1200:1318]))
        np.testing.assert_array_equal(pair[1320:],render([new])[1320:])
        np.testing.assert_array_equal(old,render([n]))

    def test_override_restore_repeat_and_absolute_evidence(self):
        from test_guitar_performance_actions import fixture,choose_second
        from printed_guitar_baseline import _rebuild_bindings
        from guitar_pattern_selection import compile_selection
        p,g,bars = fixture()
        g['default_right_hand_policy_version'] = 'v2.3'
        for i,e in enumerate(g['default_pattern_actions']):
            e.update(realization_kind='transcribed_strum',source_onset_us=i*2000000+5000,
                     evidence_refs=[f'peak/{i}'],pattern_id='TRANSCRIBED_STRUM')
        self.assertEqual(performance_measure_signature(p,bars[0]),performance_measure_signature(p,bars[1]))
        original = deepcopy(g)
        chosen = choose_second(p)['arrangements']['guitar']
        self.assertTrue(chosen['selected_pattern_actions'])
        self.assertEqual([e for e in effective_actions(chosen) if e['start_tick']<1920],[g['default_pattern_actions'][0]])
        self.assertEqual(compile_selection(p,None)[0]['arrangements']['guitar'],original)
        g['attack_events'] = deepcopy(g['default_pattern_actions'])
        measures = [dict(printed_measure=1,start=t,end=t+1920,notes=[dict(at=i) for i in (0,240,360)]) for t in (0,1920)]
        _rebuild_bindings(g,measures,g['notes'])
        self.assertEqual([e['source_onset_us'] for e in g['default_pattern_actions']],[5000,2005000])
        self.assertEqual(g['default_pattern_actions'][1]['evidence_refs'],['peak/1'])

    def test_empty_and_non_strum_windows(self):
        from source_accompaniment_quality import validate_source_coverage
        p = vf.song(8)
        rows = vf.chords(p,[0,1,2,3,4,5,6])
        p['shared_analysis']['harmony_windows'][-1]['accompaniment_rms'] = .08
        rec,old = record(p,rows)
        def run():
            return apply_default_right_hand(p,policy_version='v2.3',strum_evidence=rec,vocal_strum_evidence=old)
        plan = run()
        self.assertEqual(plan,run())
        self.assertTrue(plan['bar_assignments'][-1]['confirmed_stop'])
        shared = dict(method=dict(source_coverage_quality=dict(version=1)),measure_textures=[
            dict(start_tick=13440,end_tick=15360,measure=8,source_rms={'other':.01},attacks=[1],section='vocal',kind='block')])
        g = p['arrangements']['guitar']
        self.assertTrue(validate_source_coverage(shared,{},dict(guitar=g))['valid'])
        self.assertFalse(validate_source_coverage(shared,{},dict(guitar=dict(g,default_right_hand_plan={})))['valid'])
        p = vf.song()
        rec,old = record(p,vf.chords(p,range(8),family='piano'))
        base = deepcopy(p)
        apply_default_right_hand(base,policy_version='v2.2',vocal_strum_evidence=old)
        plan = run()
        self.assertTrue(all(b['realization_kind']=='template' for b in plan['bar_assignments']))
        for k in ('notes','default_pattern_actions'):
            self.assertEqual(base['arrangements']['guitar'][k],p['arrangements']['guitar'][k])


    def test_path_c_split_windows_and_silence(self):
        from test_default_guitar_song_plan_v22 import edge_song,arrange
        p,rows = edge_song()
        before = arrange(deepcopy(p),rows)
        rec,old = record(p,rows)
        def run():
            return apply_default_right_hand(p,policy_version='v2.3',vocal_strum_evidence=old,strum_evidence=rec)
        plan = run()
        self.assertTrue(plan['continuity_evidence']['qualified'])
        self.assertEqual(plan['continuity_evidence'],before['continuity_evidence'])
        edge = plan['bar_assignments'][24]
        self.assertEqual(edge['continuity_reason'],'reference_edge')
        self.assertEqual(edge['reference_pattern_id'],before['bar_assignments'][24]['pattern_id'])
        self.assertTrue(edge['confirmed_stop'])
        previous = deepcopy(p['arrangements']['guitar'])
        self.assertEqual(plan,run())
        self.assertEqual(previous,p['arrangements']['guitar'])

    def test_no_attack_at_harmony_change_and_real_reprojection(self):
        p = vf.song()
        h = p['harmony_v2']['measures'][1]
        h['events'] = [dict(h['events'][0],end_at=960),dict(h['events'][0],at=960,chord_id='next')]
        rows = vf.chords(p,range(8),offsets=RHYTHM)
        rows = [r for r in rows if not 2880<=r['start']*960<2900]
        rec,old = record(p,rows)
        apply_default_right_hand(p,policy_version='v2.3',vocal_strum_evidence=old,strum_evidence=rec)
        actions = p['arrangements']['guitar']['default_pattern_actions']
        self.assertNotIn(2880,[e['start_tick'] for e in actions])
        self.assertIn(3000,[e['start_tick'] for e in actions])
        self.assertTrue(all(a['pattern_id']=='TRANSCRIBED_STRUM' for a in actions))
        voice = p['accepted_vocal_project']
        initial = solver.project(rec,SongClock(voice))
        voice['timing']['score_start_quarter'] += .25
        moved = solver.project(rec,SongClock(voice))
        self.assertEqual(initial[3000],moved[2880])

    def test_source_protection_before_replacement(self):
        from instrumental_pure_strum_v3 import _classify
        from test_instrumental_pure_strum_v2 import inputs
        for kind in ('lead','motif','manual','stereo','rescued'):
            args = inputs(False)
            shared,ir,gate,g,bars,clock,chords,protected,manual,leads,fixed = args
            if kind=='lead':
                ir['lead_voice'][0]['recovered_by'] = 'source'
            if kind=='motif':
                ir['motif_voices'] = [dict(section_id='intro1')]
            if kind=='manual':
                manual.append((1920,2040))
            if kind=='stereo':
                ir['stream_meta']['intro1']['independent_lead'] = True
            if kind=='rescued':
                gate['lead_opened_intervals'] = [span(1920,2040)]
                ir['lead_voice'][0]['rescue_verified'] = True
                leads.append(dict(start_tick=1920))
            r = _classify(ir['sections'][0],ir,g,shared,chords,bars,clock,manual,fixed,gate,protected,leads)
            self.assertTrue(r['reasons'],kind)

    def test_slow_strum_classification_and_audit_tampering(self):
        def spread(p,g,m):
            for n in m['polyphonic_ir']['inner_voices']:
                n['start_seconds'] += .06 if n['pitch_midi']==60 else .03
        p,r = build(mutate=spread)
        self.assertEqual(r['pure_strum_sections'][0]['strum_count'],9)
        g = p['arrangements']['guitar']
        with patch.dict(r['pure_strum_sections'][0],replaced_by_pure_strum=[]),self.assertRaises(ValueError):
            _verify_final_attacks(p,r)
        with patch.dict(g['fingering_diagrams'][-1],grip_id='unconfirmed'),self.assertRaises(ValueError):
            _verify_final_attacks(p,r)

    def test_drum_only_decay_and_cadence_noise(self):
        p = vf.song(1)
        peaks = [peak(0),peak(480,drum_ratio=12.,raw_flux=.1),peak(720,reexcitation=.65),peak(840)]
        rec,_ = record(p,[],peaks)
        clock = SongClock(p['accepted_vocal_project'])
        extras = [dict(attacks=[dict(seconds=1.71,strength=.57,pitches=[dict(pitch_midi=48)])])]
        slots = solver.project(rec,clock,extras)
        b = p['harmony_v2']['measures'][0]
        actions,_,_ = solver.solve([(dict(b,measure=1,cadence=True,meter='4/4'),[(0,1920,b['events'][0])])],slots,clock)
        self.assertEqual([a['start_tick'] for a in actions],[0,840])

    def test_phase_boundary_cuts_local_voting(self):
        for reason in ('drums','cadence','meter','gap','fill'):
            bars = []
            for i in range(3):
                start = 1920*i
                ticks = [0,480,840,960] if i!=2 or reason!='fill' else [0,120,240,360,480,840,960,1080]
                rows = [dict(tick=start+t,tier='weak' if i==2 and t==840 else 'strong') for t in ticks]
                bars.append(dict(start_tick=start,end_tick=start+1920,candidates=rows))
            if reason in ('drums','cadence','meter'):
                bars[-1][reason] = True
            if reason=='gap':
                bars[1]['end_tick'] -= 120
            self.assertNotIn(4680,[r['tick'] for r in solver.select(bars)])

    def test_audio_interrupted_by_explicit_rest(self):
        clock = SongClock(example()[0]['accepted_vocal_project'])
        n = dict(start_tick=0,end_tick=240,string=3,pitch_midi=55,velocity=80,action_kind='strum',transcribed_strum=True)
        samples = guitar_buffer([n],clock,3600,[span(120,180)],9600,0.)
        self.assertTrue(np.any(samples[:1190]))
        self.assertFalse(np.any(samples[1200:]))

    def test_manual_lock_survives_second_preparation(self):
        from guitar_performance_actions import validate_effective_bindings
        p = vf.song(12)
        rec,old = record(p,vf.chords(p,range(12)))
        def run():
            return apply_default_right_hand(p,policy_version='v2.3',strum_evidence=rec,vocal_strum_evidence=old)
        run()
        g = p['arrangements']['guitar']
        g['notes'][0]['manual_locked'] = True
        locked = deepcopy(g['notes'][0])
        action = deepcopy(g['default_pattern_actions'][0])
        run()
        self.assertIn(locked,g['notes'])
        self.assertIn(action,g['default_pattern_actions'])
        self.assertTrue(validate_effective_bindings(g)['valid'])

    def test_acoustic_features_record_real_waveform_and_offset(self):
        import soundfile as sf
        with TemporaryDirectory() as folder:
            rate = 16000
            x = np.zeros((rate,2),dtype='float32')
            for at,hz in ((.2,220),(.22,2200),(.55,2200),(.57,220)):
                s = np.arange(1600)/rate
                y = .25*np.sin(2*np.pi*hz*s)*np.exp(-30*s)
                x[round(rate*at):round(rate*at)+len(s)] += np.column_stack([y,y*.5])
            path = Path(folder)/'wave.wav'
            sf.write(path,x,rate)
            sources = {k:dict(path=str(path),offset_seconds=.25) for k in ('other','accompaniment','drums')}
            peaks = list(evidence.waveform_peaks(sources,.25,1.25))
            for pos,sign in ((450000,1),(800000,-1)):
                found = min(peaks,key=lambda p:abs(p['time_us']-pos))
                self.assertLess(abs(found['time_us']-pos),30000)
                self.assertGreater(found['high_minus_low_us']*sign,0)
                self.assertLess(found['pan'],0)
                self.assertGreater(found['acc_strength'],0)
                self.assertGreater(found['drum_ratio'],.9)


class PhysicalCalibration(TestCase):
    def transcribe(self,peaks,*,count=1,notes=(),attacks=(),cadences=(),meter=(4,4)):
        p = vf.song(count,meter=meter)
        rec,_ = record(p,notes,peaks)
        clock = SongClock(p['accepted_vocal_project'])
        textures = [dict(attacks=[dict(seconds=t/960,strength=v) for t,v in attacks])]
        windows = [(dict(b,measure=i,meter='%d/%d'%meter,cadence=i in cadences),
                    [(b['start_tick'],b['end_tick'],b['events'][0])])
                   for i,b in enumerate(p['harmony_v2']['measures'])]
        return solver.solve(windows,solver.project(rec,clock,textures),clock)[0]

    def test_surviving_attack_and_empty_slots_with_beating(self):
        peaks = [peak(t,raw_flux=.65) for t in RHYTHM if t!=960]
        peaks.append(peak(960,raw_flux=.38,reexcitation=.93,decay=.84))
        peaks += [peak(t,raw_flux=.24,prominence=3.79,reexcitation=2.52) for t in (120,240,360,600,720,1320,1560)]
        peaks[0]['raw_flux'] = 1.
        actions = self.transcribe(peaks,attacks=[(960,1.26)])
        self.assertEqual([e['start_tick'] for e in actions],RHYTHM)
        self.assertEqual([e['token'] for e in actions],['DA','DA','UH','DA','UH','DA','DA','DA','UH'])
        self.assertAlmostEqual(actions[3]['bar_rel_flux'],.38)

    def test_quiet_bar_uses_section_reference_and_preserves_silence(self):
        peaks = [peak(i*1920,raw_flux=f) for i,f in enumerate((.9,1.,.03,1.,1.1))]
        peaks.append(peak(2*1920+1680,raw_flux=.04,raw_energy=.001,prominence=15.))
        actions = self.transcribe(peaks,count=5,cadences=[2])
        self.assertEqual([e['measure'] for e in actions],[0,1,3,4])
        self.assertEqual([e['bar_rel_flux'] for e in actions],[1.]*4)

    def test_cadence_preserves_measured_head_but_not_tail_click(self):
        peaks = [peak(i*1920) for i in (0,1,3,4)]
        t = 2*1920
        peaks += [peak(t,raw_flux=.24,raw_energy=.09,prominence=1.7,reexcitation=.9,decay=.18),
                  peak(t+1680,raw_flux=.12,raw_energy=.006,reexcitation=2.5,prominence=3.7)]
        actions = self.transcribe(peaks,count=5,cadences=[2],attacks=[(t+1680,.57)])
        local = [e for e in actions if e['measure']==2]
        self.assertEqual([(e['start_tick'],e['action_span_ticks'],e['token']) for e in local],[(t,1920,'DA')])
        clicks = self.transcribe(peaks[:-2]+peaks[-1:],count=5,cadences=[2],attacks=[(t+1680,.57)])
        self.assertFalse(any(e['measure']==2 for e in clicks))

    def test_multi_rechecks_do_not_vote_for_themselves(self):
        main = (0,3,4,7,8,11,12,14,15)
        ghosts = (1,2,5,9,10,13)
        peaks,notes,attacks = [],[],[]
        for i in range(5):
            for slot in main+ghosts:
                t = i*1920+120*slot
                flux = (1. if slot==0 else .6) if slot in main else (.26,.34,.42)[slot%3]
                peaks.append(peak(t,raw_flux=flux,prominence=4.))
                notes.extend(vf.onset(t+j*5,p) for j,p in enumerate((48,52,55)))
                if slot in main:
                    attacks.append((t,1.2))
        actions = self.transcribe(peaks,notes=notes,attacks=attacks,count=5)
        self.assertEqual([e['start_tick'] for e in actions],
                         [i*1920+120*j for i in range(5) for j in main])

    def test_multi_in_shadow_must_have_independent_local_support(self):
        peaks,notes,attacks = [],[],[]
        for i in range(5):
            t = i*1920
            peaks.extend([peak(t),peak(t+360,raw_flux=.33),peak(t+480,raw_flux=.9)])
            notes.extend(vf.onset(t+360+j*5,p) for j,p in enumerate((48,52,55)))
            if i!=2:
                attacks.append((t+360,1.1))
        actions = self.transcribe(peaks,notes=notes,attacks=attacks,count=5)
        answer = [e for e in actions if e['start_tick']==4200]
        self.assertEqual([e['evidence_tier'] for e in answer],['local'])

    def test_drum_coincidence_and_bleed(self):
        beats = [(0,4.90,.82),(480,4.15,1.38),(960,3.07,2.34),(1440,7.72,1.46)]
        peaks = [peak(t,drum_ratio=d,raw_flux=.38,prominence=1.1,reexcitation=.93) for t,d,_ in beats]
        peaks.extend(peak(t,raw_flux=1.) for t in (240,720,1200,1680))
        peaks.append(peak(360,raw_flux=.1,drum_ratio=8.,prominence=8.,reexcitation=2.))
        actions = self.transcribe(peaks,attacks=[(t,v) for t,_,v in beats])
        self.assertEqual([e['start_tick'] for e in actions],list(range(0,1920,240)))
        self.assertEqual([e['token'] for e in actions],['DA','UH']*4)

    def test_drum_coincidence_with_other_guitar_evidence(self):
        peaks = [peak(0,drum_ratio=5.,reexcitation=1.48),
                 peak(480,drum_ratio=5.,raw_flux=.5,reexcitation=1.),
                 peak(960,drum_ratio=5.,reexcitation=1.)]
        notes = [vf.onset(480,48),vf.onset(487,52)]
        actions = self.transcribe(peaks,notes=notes)
        self.assertEqual([e['start_tick'] for e in actions],[0,480])

    def test_acoustic_bias_does_not_flip_the_downbeat(self):
        for meter,n in [((4,4),4),((3,4),3)]:
            peaks = [peak(t*480,high_minus_low_us=(-32000,-8000,-18000,-22000)[t],high_low_ratio=4.)
                     for t in range(n)]
            actions = self.transcribe(peaks,meter=meter)
            self.assertEqual([e['direction'] for e in actions],['down']*n)
            self.assertTrue(all(e['direction_source']=='hand_motion' for e in actions))
            self.assertLess(actions[0]['acoustic_score'],0)
            self.assertGreater(actions[1]['acoustic_score'],0)

    def test_relative_direction_and_swing_change(self):
        peaks = [peak(t,high_minus_low_us=-24000) for t in RHYTHM]
        peaks += [peak(1920+t,high_minus_low_us=-24000) for t in range(0,1920,240)]
        actions = self.transcribe(peaks,count=2)
        self.assertEqual([e['token'] for e in actions[:9]],['DA','DA','UH','DA','UH','DA','DA','DA','UH'])
        self.assertEqual([e['token'] for e in actions[9:]],['DA','UH']*4)
        self.assertTrue(all(e['acoustic_score']==0. for e in actions))

    def test_clear_string_order_wins_even_on_an_exceptional_beat(self):
        peaks = [peak(t,high_minus_low_us=-20000) for t in (0,360,480,600,960)]
        notes = [vf.onset(t+j*12,p) for t in (360,480,600) for j,p in enumerate((64,60,55))]
        actions = self.transcribe(peaks,notes=notes)
        self.assertEqual([e['direction'] for e in actions[1:4]],['up']*3)
        self.assertTrue(all(e['direction_source']=='pitch_order' for e in actions[1:4]))

    def test_short_order_against_acoustics_preserves_swing(self):
        peaks = [peak(t,high_minus_low_us=32000 if t==480 else -20000) for t in (0,360,480,600,960)]
        notes = [vf.onset(t+j*8,p) for t in (360,480,600) for j,p in enumerate((64,60,55))]
        actions = self.transcribe(peaks,notes=notes)
        self.assertEqual([e['direction'] for e in actions[1:4]],['up','down','up'])
        self.assertFalse(any(e['clear_order'] for e in actions[1:4]))

    def test_opened_slot_is_excluded_without_vetoing_the_section(self):
        def opened(p,g,m):
            g['lead_opened_intervals'] = [span(720,840),span(1680,1800)]
        p,r = build(ticks=(0,240,480,720,960,1200,1440,1680),mutate=opened)
        _verify_final_attacks(p,r)
        actions = p['arrangements']['guitar']['default_pattern_actions']
        self.assertEqual([e['start_tick'] for e in actions],[0,240,480,960,1200,1440])
        self.assertEqual(r['gate_adjustments'],[])
        self.assertEqual(r['pure_strum_sections'][0]['strum_count'],6)
        self.assertEqual(r['pure_strum_sections'][0]['trusted_attacks'],[0,240,480,960,1200,1440])

    def test_cadence_energy_requires_timed_harmonic_decay(self):
        p = vf.song(1)
        b = p['harmony_v2']['measures'][0]
        clock = SongClock(p['accepted_vocal_project'])
        levels = [.143,.116,.081,.047]
        windows = [dict(start_tick=i*480,start_seconds=i*.5,accompaniment_rms=v,
                        harmonic_rms=.9*v,drum_ratio=.01) for i,v in enumerate(levels)]
        def play(cadence=True):
            bar = solver.context(dict(b,measure=1,meter='4/4',cadence=cadence),dict(harmony_windows=windows))
            return solver.solve([(bar,[(0,1920,b['events'][0])])],{},clock)[0]
        head, = play()
        self.assertEqual((head['start_tick'],head['action_span_ticks'],head['token']),(0,1920,'DA'))
        self.assertEqual(head['evidence_refs'],['harmony_window/0'])
        self.assertEqual(head['onset_source'],'cadence_energy_window')
        self.assertEqual(play(False),[])
        for bad in (dict(start_seconds=None),dict(start_seconds=.25),dict(harmonic_rms=.001),
                    dict(drum_ratio=.9),dict(accompaniment_rms=.05)):
            with patch.dict(windows[0],bad):
                self.assertEqual(play(),[])

    def test_flux_uses_only_the_previous_three_frames(self):
        import soundfile as sf
        rate = 16000
        x = np.random.default_rng(7).normal(0,.05,3200).astype('float32')
        with TemporaryDirectory() as d:
            path = Path(d)/'flux.wav'
            sf.write(path,x,rate,subtype='FLOAT')
            times,energy,flux,_ = evidence._features(dict(path=path),0,.2)
        win,hop = 320,64
        frames = np.lib.stride_tricks.sliding_window_view(x,win)[::hop]
        spec = np.abs(np.fft.rfft(frames*np.hanning(win),axis=-1))/win
        log = np.log1p(10.*spec)
        freq = np.fft.rfftfreq(win,1/rate)
        for band,(a,z) in enumerate(evidence.CONFIG['bands']):
            inside = (a<=freq)&(freq<=z)
            expected = [0.]
            for i in range(1,len(times)):
                change = log[i]-log[max(0,i-3):i].max(axis=0)
                expected.append(np.maximum(0,change[inside]).sum())
            np.testing.assert_allclose(flux[band],expected,rtol=1e-5,atol=1e-6)

    def test_separate_lag_centers_for_sections(self):
        p = vf.song(2)
        clock = SongClock(p['accepted_vocal_project'])
        peaks = [peak(t,high_minus_low_us=-24000 if t<1920 else 8000) for t in range(0,3840,240)]
        rec,_ = record(p,[],peaks)
        windows = [(dict(b,measure=i,meter='4/4',section_ids=[i]),[(b['start_tick'],b['end_tick'],b['events'][0])])
                   for i,b in enumerate(p['harmony_v2']['measures'])]
        actions = solver.solve(windows,solver.project(rec,clock),clock)[0]
        self.assertEqual([a['token'] for a in actions],['DA','UH']*8)
        self.assertEqual({a['acoustic_score'] for a in actions},{0.})

    def test_waveform_threshold_and_nearby_stronger_peak(self):
        peaks = [peak(0),peak(480,raw_flux=.399,prominence=12.),peak(960,raw_flux=.4),
                 peak(1440,raw_flux=.45,prominence=1.),peak(1452,raw_flux=.05,prominence=20.)]
        actions = self.transcribe(peaks)
        self.assertEqual([a['start_tick'] for a in actions],[0,960])

    def test_vocal_and_instrumental_share_clean_timing(self):
        p = vf.song(8)
        rows = vf.chords(p,range(8),offsets=RHYTHM)
        peaks = [peak(i*1920+t,raw_flux=.23 if t not in RHYTHM else .8,high_minus_low_us=-16000)
                 for i in range(8) for t in range(0,1920,120)]
        rec,old = record(p,rows,peaks)
        plan = apply_default_right_hand(p,policy_version='v2.3',strum_evidence=rec,vocal_strum_evidence=old)
        self.assertEqual(plan['strum_bar_count'],8)
        vocal = p['arrangements']['guitar']['default_pattern_actions']
        self.assertEqual([e['start_tick'] for e in vocal],[1920*i+t for i in range(8) for t in RHYTHM])
        instrumental = build()[0]['arrangements']['guitar']['default_pattern_actions']
        self.assertEqual([e['action_span_ticks'] for e in vocal[:9]],
                         [e['action_span_ticks'] for e in instrumental])

    def test_log_flux_beating_has_no_false_sweeps(self):
        import soundfile as sf
        rate = 16000
        x = np.arange(2*rate)/rate
        # 两个近频的持续音产生 4 赫兹拍频，另加两次有高次谐波的触弦。
        wave = .13*(np.sin(2*np.pi*196*x)+np.sin(2*np.pi*200*x))
        for t in (.25,1.25):
            s = x[x>=t]-t
            wave[x>=t] += sum(.025*np.cos(2*np.pi*f*s) for f in range(350,3850,350))*np.exp(-12*s)
        with TemporaryDirectory() as d:
            path = Path(d)/'beating.wav'
            sf.write(path,wave,rate)
            peaks = list(evidence.waveform_peaks(dict(other=dict(path=path)),0,2))
        self.assertTrue(peaks)
        self.assertTrue(all(p['raw_flux']>=0 and p['raw_energy']>=0 for p in peaks))
        self.assertEqual([a['start_tick'] for a in self.transcribe(peaks)],[240,1200])

    def test_new_evidence_format_and_binding(self):
        p = vf.song(1)
        full,old = record(p,[],[peak(0)])
        self.assertEqual(full['extractor_version'],'strum-flux-2')
        self.assertGreaterEqual(evidence.CONFIG['context_us'],360000)
        for field in ('raw_flux','raw_energy'):
            for value in (-1,None):
                broken = deepcopy(full)
                if value is not None:
                    broken['peaks'][0][field] = value
                else:
                    del broken['peaks'][0][field]
                broken['digest'] = _digest({k:v for k,v in broken.items() if k!='digest'})
                with self.assertRaises(ValueError):
                    evidence.validate_evidence(broken,p['shared_analysis'],old)



class BoundaryCalibration(TestCase):
    def test_early_onset_can_land_on_its_own_grip(self):
        p,gate,_ = example()
        clock = SongClock(p['accepted_vocal_project'])
        t = 960
        u = round(clock.seconds(t)*1e6)
        raw = u-9864
        self.assertTrue(gates.allowed(gate,'intro1',t))
        self.assertFalse(gates._blocked(gate,t,raw,clock,[],[0,t]))
        self.assertIsNone(gates.permit(gate,'intro1',t,raw,clock,[],[0,t]))
        self.assertIsNone(gates.permit(gate,'intro1',t,u,clock,[],[0,t]))
        self.assertIsNone(gates.permit(gate,'intro1',t,u+9864,clock,[],[0,t]))
        for early,other in [(raw,t-6),(u+9864,t+6),
                            (round(clock.seconds(t-4)*1e6),t-4),(round(clock.seconds(t+4)*1e6),t+4)]:
            self.assertIs(gates.permit(gate,'intro1',t,early,clock,[],[t,other]),False)
        self.assertIs(gates.permit(gate,'intro1',t,raw,clock,[(t-5,t-1)],[t]),False)
        for key in gates.VETO:
            blocked = dict(gate,**{key:[span(t-5,t-1)]})
            self.assertIs(gates.permit(blocked,'intro1',t,raw,clock,[],[t]),False)

    def test_projected_early_onset_keeps_its_original_time(self):
        p,gate,_ = example()
        b = p['harmony_v2']['measures'][0]
        e = b['events'][0]
        clock = SongClock(p['accepted_vocal_project'])
        t,raw = 960,990136
        notes = [vf.onset(t+offset,pitch) for offset,pitch in ((-9,48),(0,52),(9,55))]
        full,_ = record(p,notes,[peak(t,time_us=raw,raw_flux=.621,prominence=11.38)])
        slots = solver.project(full,clock)
        section = dict(kind='intro',section_id='intro1')
        def solve(boundaries):
            def limit(c):
                ok = gates.permit(gate,'intro1',c['tick'],c['source'],clock,[],boundaries)
                return c['tick'] if ok is False else c['stop']
            return solver.solve([(dict(b,measure=1,meter='4/4'),[(t,1920,e)])],slots,clock,
                                section=section,limits=limit)[0]
        action, = solve([t])
        self.assertEqual((action['start_tick'],action['source_onset_us'],action['direction']),(t,raw,'down'))
        self.assertEqual(gates.derive(gate,[action],clock,boundaries=[t])['gate_adjustments'],[])
        self.assertEqual(solve([t-5,t]),[])

    def test_other_capo_boundary_protects_ringout_and_expansion(self):
        p,gate,_ = example()
        clock = SongClock(p['accepted_vocal_project'])
        window = dict(span(489,1920),start_seconds=.509252)
        gate.update(ringout_intervals=[dict(span(240,489),end_seconds=.509252)],
                    allowed_onset_intervals=[dict(window)],texture_onset_intervals=[dict(window)])
        event = dict(section_id='intro1',id='test',pattern_id='INST_PURE_STRUM',source_scope='instrumental',
                     realization_kind='transcribed_strum',evidence_refs=['peak/0'],start_tick=480,
                     source_onset_us=509252,strings=[5,4,3,2,1])
        self.assertEqual(gates.derive(gate,[event],clock,boundaries=[480])['gate_adjustments'][0]['shift_us'],9252)
        for tick in (484,492):
            guitar = dict(configuration=dict(capo_segments=[dict(start_tick=tick)]))
            edges = gates.grip_boundaries([dict(start_tick=480,grip_id='g')],guitar)
            with self.assertRaises(ValueError):
                gates.derive(gate,[event],clock,boundaries=edges)
        self.assertEqual(gate['ringout_intervals'][0]['end_tick'],489)

    def test_weak_slot_survives_voting_but_not_a_closed_gate(self):
        p = vf.song(5)
        t = 4*1920
        slot = t+1680
        peaks = [peak(i*1920+x,raw_flux=.621) for i in range(5) for x in RHYTHM if i*1920+x<slot]
        peaks += [peak(slot,raw_flux=.2645,prominence=2.56,reexcitation=1.312),peak(slot+120,raw_flux=.3523)]
        rec,_ = record(p,[vf.onset(slot,48),vf.onset(slot+9,52)],peaks)
        textures = [dict(attacks=[dict(seconds=(t+x)/960,strength=1.) for x in RHYTHM if x!=1680])]
        clock = SongClock(p['accepted_vocal_project'])
        slots = solver.project(rec,clock,textures)
        windows = [(dict(b,measure=i,meter='4/4'),[(b['start_tick'],b['end_tick'],b['events'][0])])
                   for i,b in enumerate(p['harmony_v2']['measures'])]
        self.assertTrue(list(solver._levels(windows,slots))[-1][1][slot][1])
        gate = dict(allowed_onset_intervals=[span(0,slot-70),span(slot+90,slot+240)],
                    texture_onset_intervals=[span(0,slot-70),span(slot+90,slot+240)],
                    ringout_intervals=[span(slot-70,slot+90)])
        def limit(c):
            return c['tick'] if gates.permit(gate,'intro1',c['tick'],c['source'],clock,[],[t]) is False else c['stop']
        opened = solver.solve(windows,slots,clock)[0]
        self.assertEqual(next(e['evidence_tier'] for e in opened if e['start_tick']==slot),'local')
        played,_,selected = solver.solve(windows,slots,clock,limits=limit)
        self.assertIn(slot,[c['tick'] for c in selected])
        self.assertNotIn(slot,[e['start_tick'] for e in played])

    def test_verified_decay_filters_weak_attacks_after_the_first_beat_onset(self):
        p = vf.song(1)
        b = p['harmony_v2']['measures'][0]
        clock = SongClock(p['accepted_vocal_project'])
        positions = (0,240,600,840,960,1680)
        rec,_ = record(p,[],[peak(t,reexcitation=1.08 if t else 1.6) for t in positions])
        slots = solver.project(rec,clock)
        def play(levels,cadence=True):
            windows = [dict(start_tick=480*i,start_seconds=.5*i,accompaniment_rms=v,
                            harmonic_rms=.95*v,drum_ratio=.01) for i,v in enumerate(levels)]
            bar = solver.context(dict(b,measure=1,meter='4/4',cadence=cadence),dict(harmony_windows=windows))
            return solver.solve([(bar,[(0,1920,b['events'][0])])],slots,clock)[0]
        decay = [.1427,.1160,.0813,.0470]
        self.assertEqual([(a['start_tick'],a['action_span_ticks'],a['direction']) for a in play(decay)],
                         [(0,1920,'down')])
        self.assertEqual([a['start_tick'] for a in play([.1535,.1471,.2113,.2761])],[0,240,600,840])
        self.assertEqual([a['start_tick'] for a in play(decay,False)],list(positions))
        slots[600]['attacks'].append(('attack/0/1',625000,1.2,[48,52,55]))
        self.assertEqual([a['start_tick'] for a in play(decay)],[0,600])

    def decisions(self,arrivals,lag=0,*,ticks=(0,480,960,1440),target=480):
        p = vf.song(1)
        chord = p['harmony_v2']['measures'][0]['events'][0]
        rows = [dict(tick=t,notes=[dict(start_us=us,pitch=pitch) for us,pitch in arrivals] if t==target else [],
                     peak=peak(t,high_minus_low_us=lag if t==target else 0),chord=chord,tier='confirmed')
                for t in ticks]
        solver.directions(rows,SongClock(p['accepted_vocal_project']))
        return {r['tick']:r for r in rows}

    def test_two_strings_and_one_frame_cannot_reverse_a_beat(self):
        for delay in (9370,10000,10420,20000,40000):
            r = self.decisions([(0,64),(delay,60)],6500)[480]
            self.assertFalse(r['clear_order'])
            self.assertEqual(r['decision']['direction'],'down')
            self.assertEqual(r['decision']['direction_source'],'hand_motion')
            self.assertLess(abs(r['decision']['pitch_order_score']),.35)
        for notes in ([(0,64),(9370,60),(10420,55)],[(0,64),(0,60),(20840,55)],
                      [(0,64),(9370,60),(25000,60)],[(0,64),(3000,60),(30000,55)]):
            r = self.decisions(notes)[480]
            self.assertFalse(r['clear_order'])
            self.assertEqual(r['decision']['direction'],'down')

    def test_weak_order_does_not_reverse_the_next_sixteenth(self):
        rows = self.decisions([(0,48),(9370,52)],ticks=RHYTHM,target=1080)
        self.assertFalse(rows[1080]['clear_order'])
        self.assertEqual([rows[t]['decision']['direction'] for t in (960,1080,1200)],['down','up','down'])
        rows = self.decisions([(0,64),(10420,60)],ticks=RHYTHM,target=1200)
        self.assertEqual(rows[1200]['decision']['direction'],'down')

    def test_repeats_do_not_inflate_distinct_voter_count(self):
        notes = [(0,64),(7000,60),(22000,60),(27000,64)]
        d = self.decisions(notes)[480]['decision']
        self.assertEqual((d['pitch_order_strings'],d['pitch_order_span_us']),(2,7000))
        self.assertFalse(d['clear_order'])
        self.assertEqual(solver.pitch_order_score(
            [dict(start_us=0,pitch=64),dict(start_us=1500,pitch=60)],{1:64,2:60}),0.)

    def test_acoustic_conflict_cannot_force_a_down_sweep_on_an_upstroke(self):
        rows = self.decisions([(0,48),(10500,52),(21000,55)],-15000,ticks=RHYTHM,target=1080)
        d = rows[1080]['decision']
        self.assertLess(d['acoustic_score'],-.30)
        self.assertFalse(d['clear_order'])
        self.assertEqual(d['direction'],'up')

    def test_acoustic_conflict_protects_beat_but_neutral_slow_sweep_wins(self):
        notes = [(0,64),(10420,60),(20840,55)]
        for lag in (6500,15000):
            r = self.decisions(notes,lag)[480]
            self.assertGreater(r['decision']['acoustic_score'],.30)
            self.assertFalse(r['clear_order'])
            self.assertEqual((r['decision']['direction'],r['decision']['direction_source']),('down','hand_motion'))
        for lag in (0,-16000):
            for gap in (10000,13000,30000):
                r = self.decisions([(0,64),(gap,60),(2*gap,55)],lag)[480]
                self.assertTrue(r['clear_order'])
                self.assertEqual((r['decision']['direction'],r['decision']['direction_source']),('up','pitch_order'))

    def test_spread_must_be_consistent_across_distinct_strings(self):
        for pattern in ((64,55,60),(60,64,55),(48,55,52)):
            r = self.decisions([(i*18000,p) for i,p in enumerate(pattern)])[480]
            self.assertFalse(r['clear_order'])
            self.assertEqual(r['decision']['direction'],'down')
        r = self.decisions([(0,64),(8000,60),(16000,55)])[480]
        self.assertFalse(r['clear_order'])

    def classify_groups(self,groups,*,count=10,spacing=180,six_strings=False):
        import instrumental_pure_strum_v3 as pure
        p,gate,m = example(count=count,ticks=())
        ir = m['polyphonic_ir']
        for i,chord in enumerate(groups):
            for j,(delay,pitch) in enumerate(chord):
                n = dict(start_seconds=i*spacing/960+delay,pitch_midi=pitch,family='guitar',program=25,
                         section_id='intro1',event_id=f'g{i}_{j}')
                ir['lead_voice' if not j else 'inner_voices'].append(n)
        bars = p['accepted_vocal_project']['timing']['measure_timeline']
        clock = SongClock(p['accepted_vocal_project'])
        chords = [dict(b['events'][0],start_tick=b['start_tick'],end_tick=b['end_tick'])
                  for b in p['harmony_v2']['measures']]
        if six_strings:
            from approved_guitar_grips import require_printed
            frets = dict(zip(range(6,0,-1),(0,2,2,1,0,0)))
            grip = require_printed('E',frets.items(),0)
            for c in chords:
                c.update(root_pc=4,bass_pc=4,sounding_name='E',shape_name='E',grip_id=grip['id'],frets=frets)
        s = ir['sections'][0]
        shared = p['shared_analysis']
        def classify(view):
            return pure.classify(s,view,shared['measure_textures'],chords,bars,clock)[0]
        raw = classify(ir)
        merged = classify(pure._cluster_view(ir,'intro1',clock))
        result = pure._classify(s,ir,p['arrangements']['guitar'],shared,chords,bars,clock,[],[],gate,[],[])
        if six_strings and not result['reasons']:
            notes = [vf.onset(i*spacing+delay*960,pitch) for i,group in enumerate(groups) for delay,pitch in group]
            rec,_ = record(p,notes)
            actions,played = pure._realize(result,shared,p['arrangements']['guitar'],bars,clock,chords,
                                           solver.project(rec,clock),gate,[],[0])
            self.assertEqual(len(actions),len(groups))
            self.assertTrue(all(e['direction_source']=='pitch_order' for e in actions))
            self.assertTrue(all(e['pitch_order_strings']==6 and e['pitch_order_span_us']==60000 for e in actions))
            self.assertEqual([e['direction'] for e in actions],
                             ['down' if row[0][1]<row[-1][1] else 'up' for row in groups])
        return raw,merged,result

    def test_small_cluster_change_cannot_requalify_mixed_texture(self):
        groups = [[(0,p) for p in (48,52,55,60)] for _ in range(71)]
        groups += [[(0,48),(0,52)] for _ in range(19)]
        groups += [[(0,48)] for _ in range(16)]
        for group in groups[:6]:
            group.append((.06,64))
        for group in groups[-3:]:
            group.append((.06,52))
        raw,merged,result = self.classify_groups(groups)
        self.assertEqual(raw['metrics']['cluster_count'],115)
        self.assertAlmostEqual(raw['metrics']['share_ge2'],90/115)
        self.assertEqual(merged['metrics']['cluster_count'],106)
        self.assertAlmostEqual(merged['metrics']['share_ge2'],93/106)
        self.assertEqual(merged['reasons'],[])
        self.assertIn('few_pairs',result['reasons'])

    def test_staggered_simultaneous_pairs_are_not_slow_sweeps(self):
        groups = [[(0,48),(0,52),(.06,55)] for _ in range(32)]
        raw,merged,result = self.classify_groups(groups,count=4,spacing=240)
        self.assertIn('few_pairs',raw['reasons'])
        self.assertEqual(merged['reasons'],[])
        self.assertIn('few_pairs',result['reasons'])

    def test_genuine_ordered_six_string_sweeps_survive(self):
        pitches = (40,47,52,56,59,64)
        for pattern in ((pitches,),(pitches[::-1],),(pitches,pitches[::-1])):
            groups = [[(.012*i,p) for i,p in enumerate(pattern[j%len(pattern)])] for j in range(32)]
            raw,merged,result = self.classify_groups(groups,count=4,spacing=240,six_strings=True)
            self.assertIn('few_pairs',raw['reasons'])
            self.assertEqual(merged['reasons'],[])
            self.assertEqual(result['reasons'],[])
            self.assertEqual(len(result['slow_strum_check']['ordered_slots']),32)

    def test_sparse_slow_groups_cannot_skip_repetition_requirements(self):
        groups = [[(0,48),(.03,52),(.06,55)] for _ in range(12)]
        raw,merged,result = self.classify_groups(groups,count=4,spacing=600)
        self.assertIn('few_pairs',raw['reasons'])
        self.assertEqual(merged['reasons'],[])
        self.assertIn('few_pairs',result['reasons'])


class ShortInterlude(TestCase):
    def fixture(self,family='organ',*,manual=False):
        from instrumental_pure_strum_v3 import _classify
        from strum_interlude_v37 import Transitions
        p,gate,m = example(kind='interlude',count=4,ticks=())
        g = p['arrangements']['guitar']
        shared = p['shared_analysis']
        voice = p['accepted_vocal_project']
        bars = voice['timing']['measure_timeline']
        clock = SongClock(voice)
        a,z = 2188,4464
        s = dict(kind='interlude',section_id='test_bridge',id='test_bridge',section_status='analyzed_active',
                 start_tick=a,end_tick=z,start_seconds=a/960,end_seconds=z/960)
        shared['sections'] = [dict(kind='vocal',start_tick=0,end_tick=a),s,
                              dict(kind='vocal',start_tick=z,end_tick=7680)]
        voice['quantized_notes'] = [dict(lyric_index=2,start_tick=1800,end_tick=2640)]
        ir = m['polyphonic_ir']
        ir.update(sections=[s],stream_meta={'test_bridge':dict(mode='unified_guitar')},
                  section_status={'test_bridge':'analyzed_active'})
        ticks = [2760,2880,3000,3120,3360,3600,3720,3840,4320]
        programs = dict(organ=16,piano=0,guitar=24,strings_ensemble=48)
        for i,t in enumerate(ticks):
            for j,(pitch,name) in enumerate(((60+2*(i%2),'guitar'),(55,'guitar'),(48,family),(52,family))):
                n = dict(start_seconds=t/960+j*.003,end_seconds=(t+120)/960,pitch_midi=pitch,
                         family=name,program=programs[name],pan=.01,section_id='test_bridge',event_id=f'n{i}_{j}')
                ir['inner_voices' if j else 'lead_voice'].append(n)
        chords = [dict(b['events'][0],start_tick=b['start_tick'],end_tick=b['end_tick'])
                  for b in p['harmony_v2']['measures']]
        for k in gates.WINDOWS:
            gate[k] = [dict(span(2640,z),section_id=s['section_id'])]
        def assignment(i,start,end):
            return dict(measure=i,start_tick=(i-1)*1920,end_tick=i*1920,meter='4/4',ranges=[[start,end]],
                        realization_kind='transcribed_strum',pattern_id='TRANSCRIBED_STRUM',
                        reference_pattern_id='ref',dynamic='mf',confirmed_stop=False,category='strum')
        g.update(default_right_hand_plan=dict(policy_version='v2.3',bar_assignments=[
            assignment(1,0,1920),assignment(3,4800,5760)],strum_bar_count=2),default_pattern_actions=[])
        fixed = [dict(id='auto',source='other',role='instrumental_melody',source_melody_id='seed',
                      source_backbone_section_id=s['section_id'],source_request_pitch_midi=55,pitch_midi=55,
                      start_tick=2280,end_tick=2400,melody_accent=True,string=3,fret=0),
                 dict(id='pair',source='other',role='bass',start_tick=2400,end_tick=2880,string=5,fret=3),
                 dict(id='stray',source='other',role='harmony',start_tick=4560,end_tick=4800,string=2,fret=1)]
        g['notes'] = fixed.copy()
        full,_ = record(p,[],[peak(t) for t in (1920,2400,*ticks,4680,4800)]+[peak(4560,raw_flux=.1)])
        spans = [(0,2640),(z,7680)]
        handoff = Transitions(p,spans,[(2280,2400)] if manual else [],fixed)
        return p,s,ir,gate,g,bars,clock,chords,fixed,full,spans,handoff

    def classify(self,data,*,previous=False):
        import instrumental_pure_strum_v3 as pure
        p,s,ir,gate,g,bars,clock,chords,fixed,_,spans,handoff = data
        return pure._classify(s,ir,g,p['shared_analysis'],chords,bars,clock,handoff.manual,fixed,gate,spans,[],
                              previous=previous)

    def test_resonance_and_two_pitch_oscillation(self):
        for family in ('organ','piano'):
            data = self.fixture(family)
            before = deepcopy(data[2])
            legacy = self.classify(data,previous=True)
            self.assertTrue({'non_guitar','stepwise','lead_steps'}<=set(legacy['reasons']))
            row = self.classify(data)
            self.assertEqual(row['reasons'],[])
            self.assertEqual(row['short_strum_evidence']['lead_pitches'],[60,62])
            self.assertEqual(row['short_strum_evidence']['coincident_notes'],18)
            self.assertEqual(row['metrics'],legacy['metrics'])
            self.assertEqual(data[2],before)

    def test_small_pitch_range_alone_is_not_permission(self):
        data = self.fixture('guitar')
        self.assertEqual(self.classify(data)['reasons'],[])
        for texture in data[0]['shared_analysis']['measure_textures']:
            texture['kind'] = 'arpeggio'
        self.assertIn('low_block',self.classify(data)['reasons'])

    def test_real_keyboard_melody_and_stereo_are_excluded(self):
        for case in ('independent','off_chord','panned','solo','wide','separated','motif','rescue','partial'):
            data = self.fixture('piano')
            p,s,ir = data[:3]
            n = ir['inner_voices'][1]
            if case=='independent':
                n['start_seconds'] += .08
            elif case=='off_chord':
                n['pitch_midi'] += 1
            elif case=='panned':
                n['pan'] = .75
            elif case=='solo':
                ir['lead_voice'][3]['pitch_midi'] = 64
            elif case=='wide':
                for a in ir['lead_voice']:
                    if a['pitch_midi']==62:
                        a['pitch_midi'] = 67
            elif case=='separated':
                ir['stream_meta'][s['section_id']]['independent_lead'] = True
            elif case=='motif':
                ir['motif_voices'] = [dict(section_id=s['section_id'])]
            elif case=='rescue':
                ir['lead_voice'][2]['rescue_verified'] = True
            else:
                ir['stream_meta'][s['section_id']]['mode'] = 'mixed'
            self.assertTrue(self.classify(data)['reasons'],case)
        self.assertIn('non_guitar',self.classify(self.fixture('strings_ensemble'))['reasons'])

    def run_plan(self,data,config=None):
        import instrumental_pure_strum_v3 as pure
        p,s,ir,gate,g,bars,clock,chords,fixed,full,spans,handoff = data
        return pure.plan(p['shared_analysis'],ir,gate,g,bars,clock,chords,[(0,2880),(4464,7680)],
                         handoff.manual,[],fixed,strum_evidence=full,policy_config=config,transitions=handoff)

    def test_handoff_removes_only_proven_automatic_notes_after_pure_acceptance(self):
        from strum_interlude_v37 import restore
        data = self.fixture()
        p,s,ir,gate,g,bars,clock,chords,fixed,full,spans,handoff = data
        original = deepcopy(fixed)
        audit,actions,played = self.run_plan(data)
        section, = audit['pure_strum_sections']
        self.assertEqual(section['replaced_by_pure_strum'][0]['id'],'auto')
        self.assertEqual(fixed,original)
        removed = []
        changes = handoff.commit(fixed,removed)
        self.assertEqual(removed,original)
        self.assertFalse({n['id'] for n in fixed}&{n['id'] for n in original})
        self.assertEqual([e['start_tick'] for e in g['default_pattern_actions']],[1920,2400,4680])
        self.assertEqual([e['start_tick'] for e in actions],[2760,2880,3000,3120,3360,3600,3720,3840,4320])
        self.assertEqual(g['default_right_hand_plan']['bar_assignments'][2]['ranges'],[[4464,5760]])
        self.assertEqual(g['default_pattern_actions'][1]['action_span_ticks'],360)
        g['notes']=fixed
        restore(g,changes)
        self.assertEqual((g['notes'],g['default_pattern_actions'],g['attack_events']),([],[],[]))

    def test_locks_and_unconfirmed_interludes_cannot_retire_notes(self):
        for case in ('manual','review','choice','wrong_owner','non_chord','no_lyric','motif','no_return',
                     'no_attack','unplayable','earlier_policy'):
            import instrumental_pure_strum_v3 as pure
            data = self.fixture(manual=case=='review')
            p,s,ir,gate,g,bars,clock,chords,fixed,full,spans,handoff = data
            if case=='manual':
                g['manual_locked_note_ids']=['pair']
            elif case=='choice':
                fixed[2]['selection_action_id']='selected'
            elif case=='wrong_owner':
                fixed[0]['source_backbone_section_id']='another_section'
            elif case=='non_chord':
                fixed[0].update(source_request_pitch_midi=57,pitch_midi=57)
            elif case=='no_lyric':
                p['accepted_vocal_project']['quantized_notes'][0]['end_tick']=s['start_tick']
            elif case=='motif':
                ir['motif_voices']=[dict(section_id=s['section_id'])]
            elif case=='no_return':
                g['default_right_hand_plan']['bar_assignments'][1]['realization_kind']='template'
            elif case=='no_attack':
                full['peaks'] = [n for n in full['peaks'] if n['time_us']!=2000000]
            elif case=='unplayable':
                gate['texture_onset_intervals']=[]
            before=deepcopy(fixed)
            self.run_plan(data,pure.previous_config_digest() if case=='earlier_policy' else None)
            self.assertFalse(handoff.accepted,case)
            self.assertEqual(fixed,before)

    def test_default_generation_and_explicit_versions(self):
        import publish_new_song as publish
        import worker
        import instrumental_pure_strum_v3 as pure
        self.assertEqual(policy.CURRENT,'3.12')
        self.assertNotEqual(pure.pure_strum_config_digest(),pure.previous_config_digest())
        with self.assertRaises(ValueError):
            pure.bound_config('0'*64)
        with TemporaryDirectory() as d,patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=d,SMG_YOURMT3_EXPECTED='',SMG_YOURMT3_POLICY='required'):
            os.environ.pop('SMG_ACCOMPANIMENT_POLICY_VERSION',None)
            for version in (None,*policy.VOICE_VERSIONS):
                expected = version or '3.12'
                request = dict(action='generate')
                if version:
                    request[policy.KEY] = version
                self.assertEqual(worker.requested_accompaniment_policy(request),expected)
                self.assertEqual(publish.stage_request(request,Path(d))[policy.KEY],expected)
                p,_ = fixtures.generate(Path(d),version,intro=True)
                g = p['arrangements']['guitar']
                self.assertEqual(g['instrumental_arrangement_v2'][policy.KEY],expected)
                self.assertEqual(g['default_right_hand_policy_version'],policy.right_hand_for(expected))
                before = deepcopy(fixtures.final._performance_data(g))
                protocol = g['instrumental_voice_replay']['performance_protocol']
                self.assertEqual(protocol['version'],policy.performance_protocol_for(expected))
                # 已定稿的工程优先沿用绑定，即使外部指定了其他版本。
                override = '3.7' if expected=='3.8' else '3.8'
                with patch.dict(os.environ,SMG_ACCOMPANIMENT_POLICY_VERSION=override):
                    fixtures.final.finish_generated_guitar(p,Path(d),Path(d))
                self.assertEqual(before,fixtures.final._performance_data(p['arrangements']['guitar']))


class Offline(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(self.root),
                                     SMG_YOURMT3_EXPECTED='',SMG_YOURMT3_POLICY='required'))

    def test_protocol_four_and_four_passes(self):
        with TemporaryDirectory() as folder,patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=folder):
            p,_ = fixtures.generate(Path(folder),'3.7')
        g = p['arrangements']['guitar']
        b = g['instrumental_voice_replay']
        self.assertEqual((b['format'],b['performance_protocol']['version']),('embedded',4))
        self.assertTrue(b['strum_evidence']['peaks'])
        self.assertTrue(all(r['pattern_id']=='TRANSCRIBED_STRUM' and r['reference_pattern_id']
                            for r in g['default_right_hand_plan']['bar_assignments']))
        expected = deepcopy(fixtures.final._performance_data(g))
        with ExitStack() as stack:
            for name in ('socket.socket.connect','soundfile.SoundFile','soundfile.read',
                         'polyphonic_ir_v3.load_ymt3_cache','voice_decomposition_v3.load_ymt3_cache',
                         'instrumental_arrangement_v2.build_entry_gate','strum_transcription_evidence.extract_evidence',
                         'vocal_guitar_strum_evidence.extract_evidence','default_guitar_realization.realize_bar'):
                stack.enter_context(patch(name,side_effect=AssertionError(name)))
            fixtures.final.finish_generated_guitar(p,self.root,self.root,accompaniment_policy_version='3.7')
            self.assertEqual(expected,fixtures.final._performance_data(p['arrangements']['guitar']))
            timing = p['accepted_vocal_project']['timing']
            fixtures.printing.prepare_default_print(p,self.root,self.root/'missing','absent',self.root/'route',{},
                                                    timing['measure_timeline'],deepcopy(timing),True,None)
            self.assertEqual(expected,fixtures.final._performance_data(p['arrangements']['guitar']))
            rebuilt,status = fixtures.replay(p)
            self.assertTrue(status['instrumental_arrangement_replayed'])
            self.assertEqual(expected,fixtures.final._performance_data(rebuilt['arrangements']['guitar']))
            self.assertTrue(fixtures.printing._fresh_route(p))
        g = p['arrangements']['guitar']
        b = g['instrumental_voice_replay']
        for obj,key in [(b,'strum_evidence'),(b['performance_protocol'],'effective_gate_digest'),
                        (b,'vocal_strum_evidence'),(g['default_pattern_actions'][0],'evidence_refs'),
                        (g['notes'][0],'end_tick'),(b,'seed')]:
            with patch.dict(obj,{key:None}),self.assertRaises(ValueError):
                fixtures.replay(p)

    def test_standalone_piano_bundle(self):
        fixtures.Replay.check_snapshot(self,'3.7')

    def test_rebar_detached(self):
        p,_ = fixtures.generate(self.root,'3.7',intro=True)
        before = deepcopy(p['accepted_vocal_project']['timing'])
        with TemporaryDirectory() as folder:
            root = Path(folder)
            raw = json.dumps(p).encode()
            path = root/'project.json'
            path.write_bytes(raw)
            fixtures.rebar(p)
            with (patch('soundfile.SoundFile',side_effect=AssertionError),
                  patch('polyphonic_ir_v3.load_ymt3_cache',side_effect=AssertionError),
                  patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError)):
                fixtures.printing.prepare_default_print(p,root,path,sha256(raw).hexdigest(),root/'route',{},
                                                        before['measure_timeline'],before,True,None)
        with patch('listening_meter_projection.project_score',side_effect=AssertionError),patch('listening_score_decisions.apply_decisions',side_effect=AssertionError):
            self.assertTrue(fixtures.replay(p)[1]['instrumental_arrangement_replayed'])
