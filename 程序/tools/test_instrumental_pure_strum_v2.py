"""纯扫弦二版的原声起音、最终主奏与钢琴动作契约。"""
from copy import deepcopy
from types import SimpleNamespace
from unittest import TestCase

from accompaniment_analysis import SongClock
from instrumental_pure_strum import classify
import instrumental_pure_strum_v2 as pure
from piano_v2_arrange import _strums
from test_instrumental_pure_strum import example
from test_instrumental_v2 import span


def inputs(light=True):
    ticks = [i*1920+t for i in range(3 if light else 1,9) for t in range(0,1920,240)]
    p,gate,m = example(count=9,ticks=ticks)
    shared = p['shared_analysis']
    bars = p['accepted_vocal_project']['timing']['measure_timeline']
    chords = [dict(b['events'][0],start_tick=b['start_tick'],end_tick=b['end_tick'],measure=i)
              for i,b in enumerate(p['harmony_v2']['measures'],1)]
    gate.update(rest_intervals=[span(0,1920)],texture_attacks=[],lead_opened_intervals=[])
    for i,texture in enumerate(shared['measure_textures']):
        texture['attacks'] = []
        if not i:
            texture['kind'] = 'silence'
            continue
        if light and i>4:
            texture['kind'] = 'arpeggio'
        for offset in range(0,1920,240):
            seconds = (1920*i+offset)/960
            gate['texture_attacks'].append(seconds)
            texture['attacks'].append(dict(seconds=seconds,strength=1.,pitches=[dict(pitch_midi=p) for p in (60,64)]))
    ir = m['polyphonic_ir']
    if light:
        ir['inner_voices'] = [n for n in ir['inner_voices']
                              if n['pitch_midi']!=60 or round(n['start_seconds']*960)%480==0]
    clock = SongClock(p['accepted_vocal_project'])
    row,clusters = classify(ir['sections'][0],ir,shared['measure_textures'],chords,bars,clock)
    ir['strum_before_recovery'] = dict(intro1=dict(row=row,clusters=clusters))
    return shared,ir,gate,p['arrangements']['guitar'],bars,clock,chords,[],[],[],[]


class PureV2(TestCase):
    def test_light_intro_and_active_denominator(self):
        args = inputs()
        original = deepcopy(args[1])
        report,actions,notes = pure.plan(*args)
        self.assertEqual(args[1],original)
        row, = report['pure_strum_sections']
        self.assertEqual((row['active_measures'],row['active_block_share']),(8,.5))
        self.assertEqual(row['metrics']['cluster_count'],48)
        self.assertEqual(row['path'],'light')
        self.assertEqual(row['strum_count'],len(actions))
        self.assertEqual(actions[0]['start_tick'],1920)
        for i in (2,3):
            local = [e for e in actions if e['measure']==i]
            self.assertEqual(len(local),8)
            for e in local:
                proof = e['rhythmic_recovery']
                self.assertEqual(proof['seconds'],e['start_tick']/960)
                self.assertNotIn(i,proof['supporting_measures'])
                self.assertGreaterEqual(len(proof['supporting_measures']),2)
        self.assertTrue(all(n['source']=='instrumental_pure_strum' for n in notes))

    def test_rebar_projection_uses_seconds_not_old_number_or_tick(self):
        args = inputs()
        for t in args[0]['measure_textures']:
            t.update(measure=999,start_tick=999999,end_tick=1000001)
            for attack in t['attacks']:
                attack['tick']=999999
        report,events,_ = pure.plan(*args)
        self.assertEqual(report['pure_strum_sections'][0]['active_measures'],8)
        self.assertEqual([e['measure'] for e in events[:9]],[2]*8+[3])

    def test_holes_are_atomic_even_if_only_two_attacks_survive(self):
        for index in (1,2):
            args = inputs()
            for a in args[0]['measure_textures'][index]['attacks'][2:]:
                a['strength']=.34
            report,events,notes = pure.plan(*args)
            self.assertFalse(events or notes or report['pure_strum_sections'])
            self.assertEqual(report['pure_strum_diagnostics'][0]['reasons'],['coverage'])

    def test_no_acoustic_pair_without_gate_or_chord(self):
        for fault in ('gate','chord','grip','ordinary','texture'):
            args = inputs()
            if fault=='gate':
                args[2]['texture_attacks'] = [a+.071 for a in args[2]['texture_attacks']]
            elif fault=='chord':
                for a in args[0]['measure_textures'][2]['attacks']:
                    a['pitches'] = [dict(pitch_midi=p) for p in (61,63)]
            elif fault=='grip':
                args[6][2]['grip_id']='invalid'
            else:
                args[2]['allowed_onset_intervals' if fault=='ordinary' else 'texture_onset_intervals']=[]
            self.assertFalse(pure.plan(*args)[1],fault)

    def test_missing_gate_does_not_turn_active_bar_into_silence(self):
        for key in ('texture_onset_intervals','allowed_onset_intervals'):
            args=inputs()
            args[2][key]=[span(0,3840),span(5760,9*1920)]
            report,events,_=pure.plan(*args)
            self.assertFalse(events)
            self.assertIn('coverage',report['pure_strum_diagnostics'][0]['reasons'])

    def test_strength_compared_with_peak_before_gate_filter(self):
        args=inputs()
        attacks=args[0]['measure_textures'][2]['attacks']
        attacks[0]['strength']=4.
        args[2]['texture_attacks'].remove(attacks[0]['seconds'])
        self.assertFalse(pure.plan(*args)[1])

    def test_silence_and_ringout_remove_retriggers(self):
        args=inputs()
        args[2]['ringout_intervals']=[span(3840,5760)]
        args[2]['lead_opened_intervals']=[span(2400,2650)]
        report,actions,_=pure.plan(*args)
        self.assertEqual(report['pure_strum_sections'][0]['active_measures'],7)
        self.assertFalse(any(3840<=e['start_tick']<5760 or 2400<=e['start_tick']<2650 for e in actions))

    def test_final_lead_veto_on_both_paths(self):
        for light in (True,False):
            self.assertTrue(pure.plan(*inputs(light))[1])
            for key in ('recovered_by','rescue_verified','motif_voices','was_stereo_split',
                        'stereo_separated','split_reason','manual','locked'):
                args=inputs(light)
                ir=args[1]
                if key=='manual':
                    args[8].append((2800,2920))
                elif key=='locked':
                    args[3]['notes'].append(dict(id='manual',start_tick=1920,end_tick=2200,user_locked=True))
                elif key=='motif_voices':
                    ir[key]=[dict(section_id='intro1',motif_id='a')]
                elif key in ('recovered_by','rescue_verified'):
                    ir['lead_voice'][0][key]='acoustic_gap' if key=='recovered_by' else True
                else:
                    ir['stream_meta']['intro1'][key]='hard_pan' if key=='split_reason' else True
                self.assertFalse(pure.plan(*args)[1],(light,key))

    def test_sparse_exceptions_and_thresholds(self):
        for key,value in (('cluster_count',23),('chord_clusters',15),('guitar_share',.89),
                          ('mean_cluster_size',2.29),('share_ge2',.79),('share_ge3',.34),
                          ('chord_match',.77),('chord_tested',35),('step_rate',.21),('lead_step_rate',.30)):
            args=inputs()
            args[1]['strum_before_recovery']['intro1']['row']['metrics'][key]=value
            self.assertFalse(pure.plan(*args)[1],key)
        args=inputs()
        args[1]['strum_before_recovery']['intro1']['row']['reasons'].append('independent_lead')
        self.assertFalse(pure.plan(*args)[1])

    def test_expanded_duration_and_nearby_candidates(self):
        args=inputs()
        clusters=args[1]['strum_before_recovery']['intro1']['clusters']
        clusters.append(dict(start_tick=5880,start_seconds=5880/960,size=3))
        report,actions,notes=pure.plan(*args)
        self.assertTrue(actions)
        self.assertEqual(len([e for e in actions if e['start_tick'] in (5760,5880)]),1)
        by_id={n['id']:n for n in notes}
        for action in actions:
            for i,nid in enumerate(action['note_ids']):
                self.assertGreaterEqual(by_id[nid]['end_tick']-action['start_tick']-4*i,120)

    def test_piano_maps_every_recovered_action(self):
        args=inputs()
        report,events,_=pure.plan(*args)
        for e in events:
            self.assertEqual((e['pattern_id'],e['source_scope']),('INST_PURE_STRUM','instrumental'))
        source=SimpleNamespace(instrumental_arrangement_v2=dict(strum_groups=events),gate=args[2],clock=args[5])
        bars=[dict(b,measure=b['number'],form='verse',energy=.4,arch=.5) for b in args[4]]
        keys=[c['chord_id'] for c in args[6]]
        played=_strums(source,report['pure_strum_sections'][0],args[6],bars,
                       dict.fromkeys(keys,48),dict.fromkeys(keys,(60,64,67)))
        self.assertEqual({n['source_id'] for n in played if n['role']=='strum'},{e['id'] for e in events})
