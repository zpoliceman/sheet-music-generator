"""纯扫弦的证据、门控、重音、播放和重放。合成的多音事件均基于 C 大三和弦。"""
from copy import deepcopy
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from unittest import TestCase,main
from unittest.mock import patch

import numpy as np

from accompaniment_analysis import SongClock
from accompaniment_export import _synthesis_buffer
from guitar_finger_continuity import validate_finger_continuity
from guitar_pattern_performance import performance_notes
from guitar_performance_actions import validate_effective_bindings
from instrumental_arrangement_v2 import rebuild_instrumentals_v2
from instrumental_finalization_v2 import finish_generated_guitar, replay_final_project, _performance_digest
from instrumental_pure_strum import classify, PATTERN, VERSION
from instrumental_rhythm_v2 import _verify_final_attacks
import score_audio_delivery as audio
from test_instrumental_v2 import fixture, observed, span


def example(kind='intro', *, count=1, pickup=None, ticks=range(0,1920,240)):
    p = fixture(count=count,kind=kind,pickup_ticks=pickup)
    s = p['shared_analysis']['sections'][0]
    s['id'] = 'intro1'
    bars = p['accepted_vocal_project']['timing']['measure_timeline']
    p['shared_analysis']['measure_textures'] = [dict(b,kind='block') for b in bars]
    gate = dict(allowed_onset_intervals=[span(0,s['end_tick'])],texture_onset_intervals=[span(0,s['end_tick'])],
                rest_intervals=[],ringout_intervals=[],digest='test',source_bindings={'mix':{'sha256':'test'}})
    ir = dict(lead_voice=[],inner_voices=[],sections=[dict(s,section_id='intro1',section_status='analyzed_active')],
              section_status={'intro1':'analyzed_active'},stream_meta={'intro1':dict(mode='unified_guitar')})
    melody = dict(notes=[],polyphonic_ir=ir,digest='test',bindings={})
    for tick in ticks:
        for pitch in (67,64,60):
            n = dict(start_seconds=tick/960,pitch_midi=pitch,family='guitar',program=25,section_id='intro1',
                     event_id=f'p{pitch}_{tick}')
            if pitch==67:
                ir['lead_voice'].append(n)
                melody['notes'].append(dict(observed(tick,pitch),polyphonic_event_id=n['event_id']))
            else:
                ir['inner_voices'].append(n)
    return p,gate,melody


def check(p,melody):
    chords = [dict(e,start_tick=b['start_tick']+e['at'],end_tick=b['start_tick']+e['end_at'])
              for b in p['harmony_v2']['measures'] for e in b['events']]
    voice = p['accepted_vocal_project']
    ir = melody['polyphonic_ir']
    return classify(ir['sections'][0],ir,p['shared_analysis']['measure_textures'],chords,
                    voice['timing']['measure_timeline'],SongClock(voice))[0]


def build(p,gate,melody):
    with patch('instrumental_arrangement_v2.build_entry_gate',return_value=gate), \
         patch('instrumental_arrangement_v2.extract_melody',return_value=melody):
        report = rebuild_instrumentals_v2(p)
    _verify_final_attacks(p,report)
    return p['arrangements']['guitar'],report


class ClassificationTests(TestCase):
    def test_recorded_windows_audio_is_mapped_before_joining_score_folder(self):
        from instrumental_entry_gate import resolve_sources
        with TemporaryDirectory() as temp:
            workspace = Path(temp).resolve()
            recording = workspace / 'other.wav'
            recording.write_bytes(b'other')
            with patch('workspace_location.workspace_root', return_value=workspace), \
                 patch('workspace_location.historical_roots', return_value=(PureWindowsPath('E:/songs'),)):
                shared = {'input_binding': {'sources': {'other': {'path': r'E:\songs\other.wav'}}}}
                found = resolve_sources(shared, None, workspace / 'score')
                self.assertEqual(found['other']['path'], str(recording))
                shared['input_binding']['sources']['other']['sha256'] = '0'*64
                with self.assertRaisesRegex(ValueError, 'SHA-256'):
                    resolve_sources(shared, None, workspace / 'score')

    def test_guitar_intro_pickup_interlude_outro(self):
        for kind,pickup in [('intro',None),('intro',360),('interlude',None),('outro',None),('instrumental',None)]:
            with self.subTest(kind=kind,pickup=pickup):
                p,gate,m = example(kind,count=2 if pickup else 1,pickup=pickup)
                with patch('instrumental_arrangement_v2.add_texture',side_effect=AssertionError('不允许填充')):
                    g,r = build(p,gate,m)
                self.assertEqual(r['pure_strum_sections'],g['pure_strum_sections'])
                self.assertEqual(r['pure_strum_sections'][0]['kind'],kind)
                expected = list(range(0,1920,240))
                if pickup:
                    # 240 距弱起小节末 360 仅剩 120，第二根弦的实响只有 116。
                    expected.remove(240)
                    self.assertEqual(r['pure_strum_sections'][0]['discard_counts'],{'short_release':1})
                self.assertEqual(r['pure_strum_sections'][0]['strum_count'],len(expected))
                self.assertTrue(validate_effective_bindings(g)['valid'])
                self.assertTrue(validate_finger_continuity(g,p['accepted_vocal_project'])['valid'])
                actions = g['default_pattern_actions']
                self.assertEqual([e['start_tick'] for e in actions],expected)
                self.assertEqual(len(actions),len(r['strum_groups']))
                self.assertEqual(len(actions),len(g['attack_events']))
                for e in actions:
                    self.assertEqual((e['pattern_id'],e['kind'],e['source_scope']),(PATTERN,'strum','instrumental'))
                    order = e['strings']
                    self.assertGreaterEqual(len(order),2)
                    step = -1 if e['direction']=='down' else 1
                    self.assertEqual(order,list(range(order[0],order[-1]+step,step)))
                    self.assertGreaterEqual(e['action_span_ticks'],120)
                for n in performance_notes(g):
                    self.assertGreaterEqual(n['end_tick']-n['start_tick'],120)
                    self.assertTrue(any(w['start_tick']<=n['start_tick']<w['end_tick']
                                        for w in gate['texture_onset_intervals']))

    def test_cross_pitch_window_includes_48_but_not_50_ms(self):
        p,_,m = example()
        for delay,expected in ((.048,8),(.050,16)):
            for n in m['polyphonic_ir']['inner_voices']:
                n['start_seconds'] = round(n['start_seconds']*4)/4+delay
            row = check(p,m)
            self.assertEqual(row['metrics']['cluster_count'],expected)
            self.assertEqual(row['is_pure_strum'],delay==.048)

    def test_dense_guitar_with_three_block_bars_of_ten(self):
        p,_,m = example(count=10,ticks=range(0,19200,240))
        for bar in p['shared_analysis']['measure_textures'][3:]:
            bar['kind'] = 'arpeggio'
        row = check(p,m)
        self.assertEqual(row['reasons'],['low_block'])
        self.assertEqual(row['metrics']['block_share'],.30)

    def test_stereo_modes_and_rescue(self):
        for data in [dict(mode='strum_vs_lead'),dict(mode='stereo_split_R',split_reason='strum_vs_lead'),
                     dict(was_stereo_split=True),dict(split_reason='hard_pan')]:
            p,_,m = example()
            m['polyphonic_ir']['stream_meta']['intro1']=data
            self.assertIn('independent_lead',check(p,m)['reasons'])
        p,_,m = example()
        ir = m['polyphonic_ir']
        ir['lead_voice'][0]['rescue_verified']=True
        self.assertIn('rescued_lead',check(p,m)['reasons'])
        ir['lead_voice'][0]['rescue_verified']=False
        for n in ir['lead_voice']:
            n['pan'] = .65
        self.assertIn('independent_lead',check(p,m)['reasons'])

    def test_moving_inner_lead_under_fixed_top(self):
        p,_,m = example()
        ir = m['polyphonic_ir']
        for i,n in enumerate(ir['lead_voice']):
            n['pitch_midi']=62+i%2
        for n in ir['inner_voices']:
            if n['pitch_midi']==64:
                n['pitch_midi']=72
        row = check(p,m)
        self.assertEqual(row['metrics']['step_rate'],0)
        self.assertIn('lead_steps',row['reasons'])

    def test_short_no_evidence_non_guitar_and_wrong_chord(self):
        p,_,m = example('interlude',ticks=range(0,1200,240))
        self.assertIn('few_chords',check(p,m)['reasons'])
        p,_,m = example()
        ir=m['polyphonic_ir']
        ir['section_status']['intro1']='no_evidence'
        self.assertIn('no_evidence',check(p,m)['reasons'])
        ir['section_status']['intro1']='analyzed_active'
        for family,program,expected in [('piano',0,False),('drums',25,False),('strings_ensemble',40,False),
                                        ('synth_pad',91,False),('other',31,True),('guitar',0,True)]:
            for n in ir['lead_voice']+ir['inner_voices']:
                n.update(family=family,program=program)
            self.assertEqual(check(p,m)['is_pure_strum'],expected)
        p['harmony_v2']['measures'][0]['events'][0]['root_pc']=1
        self.assertIn('chord_mismatch',check(p,m)['reasons'])

    def test_manual_melody_veto(self):
        from test_instrumental_rhythm_v2 import note
        p,gate,m = example()
        locked=note(0,role='instrumental_melody',manual_locked=True,melody_accent=True,finger=0)
        p['arrangements']['guitar']['notes']=[locked]
        g,r=build(p,gate,m)
        self.assertEqual(g['pure_strum_sections'],[])
        self.assertIn('manual',r['pure_strum_diagnostics'][0]['reasons'])
        self.assertIn(locked,g['notes'])


class BoundaryTests(TestCase):
    def test_next_section_keeps_its_melody_and_texture(self):
        from instrumental_fingerstyle_v2 import add_texture
        p,gate,m=example(count=2)
        first=p['shared_analysis']['sections'][0]
        first.update(end_tick=1920,end_seconds=2.)
        second=dict(first,id='second',kind='interlude',start_tick=1920,end_tick=3840,
                    start_seconds=2.,end_seconds=4.)
        p['shared_analysis']['sections'].append(second)
        ir=m['polyphonic_ir']
        ir['sections']=[dict(s,section_id=s['id'],section_status='analyzed_active') for s in (first,second)]
        ir['section_status']['second']='analyzed_active'
        m['notes'].append(dict(observed(1920,64),section_id='second'))
        for key in ('texture_onset_intervals','allowed_onset_intervals'):
            gate[key]=[span(0,1920),dict(span(1920,3840),section_id='second',section='interlude')]
        with patch('instrumental_arrangement_v2.add_texture',wraps=add_texture) as ordinary:
            g,r=build(p,gate,m)
        self.assertEqual(ordinary.call_args.args[4],gate['texture_onset_intervals'][1:])
        self.assertTrue(all(n['source']=='instrumental_pure_strum' for n in g['notes'] if n['start_tick']<1920))
        self.assertTrue(any(n['role']=='instrumental_melody' and n['start_tick']==1920 for n in g['notes']))
        self.assertEqual([s['is_pure_strum'] for s in r['pure_strum_diagnostics']],[True,False])

    def test_bad_grip_id_and_no_texture_window(self):
        p,gate,m=example(count=2,ticks=range(0,3840,240))
        p['harmony_v2']['measures'][1]['events'][0]['grip_id']='unknown'
        g,r=build(p,gate,m)
        self.assertEqual(r['pure_strum_sections'][0]['discard_counts'],dict(no_grip=8))
        self.assertTrue(all(n['end_tick']<=1920 for n in g['notes']))
        p,gate,m=example()
        gate['texture_onset_intervals']=[]
        g,r=build(p,gate,m)
        self.assertFalse(g['pure_strum_sections'])
        self.assertEqual(r['pure_strum_diagnostics'][0]['discard_counts'],dict(outside_texture=8))
        self.assertTrue(all(n['role']=='instrumental_melody' for n in g['notes']))

    def test_strong_beat_and_short_offbeat_pairs(self):
        p,gate,m=example(ticks=(0,240,480,720,960,1080,1320,1560))
        g,r=build(p,gate,m)
        actions=g['default_pattern_actions']
        self.assertEqual([(e['direction'],e['strong']) for e in actions[:5]],
                         [('down',True),('up',False),('down',False),('up',False),('down',True)])
        self.assertFalse(any(b['start_tick']-a['start_tick']<=360 and a['direction']==b['direction']=='up'
                             for a,b in zip(actions,actions[1:])))

    def test_reopened_lead_tail_rest_and_lyrics_no_refill(self):
        p,gate,m = example()
        gate.update(texture_onset_intervals=[span(0,600),span(960,1920)],
                    lead_opened_intervals=[span(600,840)],ringout_intervals=[span(840,1000)],
                    rest_intervals=[span(1200,1430)])
        p['accepted_vocal_project']['quantized_notes'] = [dict(lyric_index=0,start_tick=1680,end_tick=1920)]
        g,r=build(p,gate,m)
        self.assertEqual([e['start_tick'] for e in g['default_pattern_actions']],[0,240,480,1440])
        self.assertEqual(r['pure_strum_sections'][0]['discard_counts'],
                         dict(lead_opened=1,ringout=1,rest=1,protected=1))
        self.assertTrue(all(n['end_tick']<=1200 or 1430<=n['start_tick']<n['end_tick']<=1680
                            for n in performance_notes(g)))

    def test_8880_trim_upstroke_or_drop(self):
        for end,expected in ((8888,[8880,8884]),(8884,[])):
            p,gate,m=example(count=5,ticks=[7200,7440,7680,7920,8160,8400,8640,8880])
            gate.update(texture_onset_intervals=[span(0,end)],ringout_intervals=[span(end,9600)])
            g,r=build(p,gate,m)
            self.assertEqual([n['start_tick'] for n in performance_notes(g) if n['start_tick']>=8880],expected)
            if expected:
                self.assertEqual(g['default_pattern_actions'][-1]['strings'],[1,2])
                self.assertEqual(r['pure_strum_sections'][0]['shortened'][0]['start_tick'],8880)

    def test_one_grid_gap_and_bad_grips(self):
        p,gate,m=example(count=2,ticks=[0,120,240,480,720,960,1200,1920,2160])
        p['harmony_v2']['measures'][1]['events'][0].update(sounding_name='N.C.',root_pc=None,frets={})
        g,r=build(p,gate,m)
        self.assertEqual([e['start_tick'] for e in g['default_pattern_actions']],[0,240,480,720,960,1200])
        self.assertEqual(r['pure_strum_sections'][0]['discard_counts'],dict(short_gap=1,no_grip=2))
        self.assertTrue(all(n['end_tick']-n['start_tick']>=120 for n in performance_notes(g)))

    def test_held_string_stops_before_capo_change(self):
        p,gate,m=example()
        p['arrangements']['guitar']['configuration']['capo_segments']=[dict(start_tick=1100,capo_fret=1)]
        g,r=build(p,gate,m)
        self.assertTrue(all(n['end_tick']<=1100 for n in g['notes']))
        self.assertEqual(r['pure_strum_sections'][0]['discard_counts']['no_grip'],3)


class AuditTests(TestCase):
    def test_repeated_preparation_keeps_only_one_action_per_onset(self):
        p,gate,m=example()
        g,r=build(p,gate,m)
        original=deepcopy(g)
        evidence=r['replay']['evidence']
        rebuilt=rebuild_instrumentals_v2(p,bound_evidence=evidence)
        self.assertEqual(p['arrangements']['guitar'],original)
        self.assertEqual(rebuilt['digest'],r['digest'])
        self.assertEqual(len({a['start_tick'] for a in original['default_pattern_actions']}),8)

    def test_removed_accent_and_diagnostics_fail_even_without_a_replacement(self):
        p,gate,m=example()
        p['shared_analysis']['measure_textures'][0]['kind']='arpeggio'
        g,r=build(p,gate,m)
        nid=next(n['id'] for n in r['pre_classification_leads'] if n['melody_accent'])
        for rows in (g['notes'],r['diagnostics']):
            rows[:]=[n for n in rows if n['id']!=nid]
        for e in g['attack_events']:
            e['note_ids']=[i for i in e['note_ids'] if i!=nid]
        g['attack_events']=[e for e in g['attack_events'] if e['note_ids']]
        with self.assertRaisesRegex(ValueError,'重音'):
            _verify_final_attacks(p,r)

    def test_cannot_remove_or_forge_audit(self):
        p,gate,m=example()
        g,r=build(p,gate,m)
        for target in (g,r):
            self.assertEqual(len(target['pure_strum_sections'][0]['replaced_by_pure_strum']),8)
            target['pure_strum_sections'][0]['replaced_by_pure_strum'].pop()
            with self.assertRaises(ValueError):
                _verify_final_attacks(p,r)

    def test_v2_offline_recompute_rejects_forged_actions_and_audit(self):
        from harmonic_drum_adaptive import refresh_shared
        from test_harmonic_drum_adaptive import source_project
        with TemporaryDirectory() as directory:
            folder=Path(directory)
            p,_,cache=source_project(folder)
            v=p['accepted_vocal_project']
            s=p['shared_analysis']=refresh_shared(p['shared_analysis'],v,(cache.parent,))
            demo,gate,m=example()
            s['sections']=demo['shared_analysis']['sections']
            s['measure_textures']=demo['shared_analysis']['measure_textures']
            with patch('instrumental_arrangement_v2.build_entry_gate',return_value=gate), \
                 patch('instrumental_arrangement_v2.extract_melody',return_value=m):
                finish_generated_guitar(p,folder,folder,voice_policy_version='3.2')
            g=p['arrangements']['guitar']
            self.assertTrue(g['pure_strum_sections'])
            binding=g['instrumental_voice_replay']
            self.assertEqual(binding['instrumental_evidence']['pure_strum_policy_version'],VERSION)
            cache.unlink()
            def replay(track):
                return replay_final_project(p['shared_analysis'],p['accepted_vocal_project'],track)[0]
            with patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError('重新门控')), \
                 patch('instrumental_arrangement_v2.extract_melody',side_effect=AssertionError('读音轨')), \
                 patch('harmonic_drum_adaptive.read_cached_feature',side_effect=AssertionError('读声学缓存')), \
                 patch('polyphonic_ir_v3.load_ymt3_cache',side_effect=AssertionError('读多音缓存')):
                self.assertEqual(replay(g)['instrumental_arrangement_v2'],p['instrumental_arrangement_v2'])
                for change in ('remove','classification','direction','id','source_id','melody_accent',
                               'reason','polyphonic_event_id','delete_row','version','digest','evidence'):
                    with self.subTest(change=change):
                        bad=deepcopy(g)
                        b=bad['instrumental_voice_replay']
                        protocol=b['performance_protocol']
                        section=bad['pure_strum_sections'][0]
                        rows=section['replaced_by_pure_strum']
                        if change=='remove':
                            del bad['pure_strum_sections']
                        elif change=='classification':
                            section['metrics']['guitar_share']=.1
                        elif change=='delete_row':
                            rows.pop()
                        elif change in ('direction','id'):
                            action=bad['default_pattern_actions'][0]
                            action[change]='up' if change=='direction' else 'forged'
                        elif change=='version':
                            del b['instrumental_evidence']['pure_strum_policy_version']
                        elif change=='evidence':
                            del b['instrumental_evidence']
                        elif change=='digest':
                            bad['instrumental_arrangement_v2']['digest']='fake'
                        else:
                            rows[0][change]='fake'
                        # 同步伪造动作快照与摘要，迫使重放程序独立重算。
                        for k in list(protocol['fields']):
                            if k in bad:
                                protocol['fields'][k]=deepcopy(bad[k])
                            else:
                                del protocol['fields'][k]
                        protocol['digest']=_performance_digest(b,protocol['fields'])
                        with self.assertRaises(ValueError):
                            replay(bad)

    def test_audio_levels_and_sample_projection(self):
        p,gate,m=example()
        g,r=build(p,gate,m)
        played=audio.expanded_notes(p)
        levels={n['start_tick']:n['velocity'] for n in played}
        self.assertEqual([levels[t] for t in (0,240,480)],[82,59,72])
        self.assertLess(max(levels.values()),118)
        for direction,strong,lo,hi in [('down',True,78,86),('down',False,68,76),('up',False,54,64)]:
            for dynamic in ('p','mp','mf','f'):
                e=dict(kind='strum',direction=direction,strong=strong,dynamic=dynamic)
                for role in ('bass','harmony'):
                    self.assertTrue(lo<=audio._velocity(dict(role=role),'interlude',e)<=hi)
        voice=p['accepted_vocal_project']
        samples,_=_synthesis_buffer(g,voice,audio.SAMPLE_RATE)
        formal=audio.synthesize_guitar_samples(played,SongClock(voice),len(samples),[])
        self.assertTrue(0<float(np.abs(formal).max())<1.)
        np.testing.assert_allclose(samples*(.88/float(np.abs(samples).max())),formal[:,0],atol=1e-6)


if __name__=='__main__':
    main()
