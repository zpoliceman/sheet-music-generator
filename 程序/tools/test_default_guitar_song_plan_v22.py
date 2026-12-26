"""演唱段持续扫弦的资格、局部判断与跨界保护。"""
from copy import deepcopy
import json
from unittest import TestCase
from unittest.mock import patch

import default_guitar_song_plan_v22 as v22
import guitar_strum_continuity as continuity
from default_guitar_realization import apply_default_right_hand, _windows
from default_guitar_windows_v22 import windows
from guitar_performance_actions import validate_effective_bindings
from test_default_guitar_song_plan_v21 import interlude,swept,ARP
from test_instrumental_rhythm_v2 import note
from test_vocal_guitar_strum_evidence import LIBRARY,DIGEST,song,chords,packed,planned

OFFSETS=(0,480,720,1200,1440,1680)


def arrange(p,events):
    return apply_default_right_hand(p,policy_version='v2.2',vocal_strum_evidence=packed(p,events))


def drums(p,start,end):
    for i in range(start,end):
        p['shared_analysis']['measure_textures'][i]['kind']='block'
        p['shared_analysis']['harmony_windows'][i].update(accompaniment_rms=.23,harmonic_rms=.20,
                                                         drum_ratio=.61,drum_rms=.16)


def edge_song(levels=(.242,.289,.279,.275), *, connected=True, hit=False, label=None):
    """取实测两节的能量，在不同位置模拟末音跨入间奏，拆分后露出前 1680 tick。"""
    p=song(30)
    events=chords(p,[*range(12),*range(26,30)])
    if hit:
        events.extend(chords(p,[24]))
    if label:
        events.extend(chords(p,[24],family=label,pitches=(60,),offsets=(0,)))
    drums(p,12,25)
    a=24*1920
    shared=p['shared_analysis']
    shared['sections']=[dict(kind='vocal',start_tick=0,end_tick=a+1728),
                        dict(kind='interlude',start_tick=a+1728,end_tick=26*1920),
                        dict(kind='vocal',start_tick=26*1920,end_tick=30*1920)]
    shared['measure_textures'][23]['attack_grid_ticks']=list(OFFSETS)
    g=p['arrangements']['guitar']
    g['notes'].append(note(a+1680,section='vocal',length=240))
    if not connected:
        g['notes'][24].update(manual_locked=True,end_tick=a+720)
        g['notes'].append(note(a+960,section='vocal'))
    beats=shared['harmony_windows']
    beats[23]['accompaniment_rms']=.250
    beats[24:25]=[dict(beats[24],start_tick=a+i*480,end_tick=a+(i+1)*480,accompaniment_rms=x)
                  for i,x in enumerate(levels)]
    return p,events


def section_rows():
    p=song(20)
    evidence=packed(p,chords(p,range(20)))
    bars=[b for b,_,_ in _windows(p)]
    return bars,continuity.observe(p,bars,evidence)


class Continuous(TestCase):
    def test_distorted_reference_edge_continues_without_guitar_hits(self):
        for label in (None,'piano','strings_ensemble'):
            with self.subTest(label=label):
                p,events=edge_song(label=label)
                bars=[b for b,_,_ in windows(p)]
                rows=continuity.observe(p,bars,packed(p,events))
                self.assertEqual((rows[24]['rms'],rows[25]['rms']),(.250,.277))
                self.assertTrue(rows[25]['linked'] and rows[25]['strong_drums'])
                self.assertFalse(rows[24]['hit'] or rows[25]['hit'] or rows[25]['cadence'])
                plan=arrange(p,events)
                anchor,edge=plan['bar_assignments'][23:25]
                self.assertEqual(anchor['continuity_reason'],'reference')
                self.assertEqual(edge['continuity_reason'],'reference_edge')
                self.assertEqual((edge['pattern_id'],edge['dynamic']),(anchor['pattern_id'],'f'))
                self.assertEqual((plan['strum_bar_count'],plan['macro_switches']),(29,0))
                self.assertEqual(edge['ranges'],[[24*1920,24*1920+1680]])
                validate_effective_bindings(p['arrangements']['guitar'])

    def test_reference_edge_rejects_drop_at_threshold_and_silence(self):
        for drop,expected in ((3.99,'reference_edge'),(4.,None),(6.,None)):
            with self.subTest(drop=drop):
                p,events=edge_song(levels=(.250*10**(-drop/20),)*4)
                self.assertEqual(arrange(p,events)['bar_assignments'][24]['continuity_reason'],expected)
        p,events=edge_song(levels=(0.,)*4)
        self.assertIsNone(arrange(p,events)['bar_assignments'][24]['continuity_reason'])

    def test_reference_edge_requires_drums_connection_and_no_cadence(self):
        for case in ('weak','gap','cadence'):
            with self.subTest(case=case):
                if case=='cadence':
                    p,events=edge_song(levels=(.40,.30,.25,.16))
                else:
                    p,events=edge_song(connected=case!='gap')
                if case=='weak':
                    for beat in p['shared_analysis']['harmony_windows'][24:28]:
                        beat['drum_rms']=0.
                edge=arrange(p,events)['bar_assignments'][24]
                self.assertEqual(edge['continuity_reason'],'cadence' if case=='cadence' else None)

    def test_reference_edge_compares_only_the_linked_original_neighbor(self):
        numbers=[10,11,12,13]
        rows={n:dict(rms=.25,strong_drums=True,cadence=False,hit=False,valid=True,linked=True)
              for n in numbers}
        rows[10]['rms']=.15
        rows[11].update(linked=False,rms=.16)
        # 左边能量相近却不相连，只有右边的原鼓组小节可以支持第 11 节。
        self.assertFalse(v22._reference_edge(1,numbers,rows,{10}))
        self.assertTrue(v22._reference_edge(1,numbers,rows,{10,12}))
        rows[12]['rms']=.30
        self.assertFalse(v22._reference_edge(1,numbers,rows,{10,12}))
        # 第 12 节即便已被局部补扫，也不能把第 13 节纳入原鼓组窗口。
        self.assertFalse(v22._reference_edge(3,numbers,rows,{11}))

    def test_reference_edge_keeps_clean_hit_when_anchor_level_missing(self):
        for hit in (True,False):
            p,events=edge_song(hit=hit)
            p['shared_analysis']['harmony_windows'][23]['accompaniment_rms']=0.
            edge=arrange(p,events)['bar_assignments'][24]
            self.assertEqual(edge['continuity_reason'],'reference_edge' if hit else None)

    def test_reference_edge_does_not_change_original_eligibility(self):
        for hit in (False,True):
            p,events=edge_song(hit=hit)
            original=[b for b,_,_ in _windows(p)]
            evidence=packed(p,events)
            before=v22.plan_song(p,original,LIBRARY,DIGEST,evidence)
            after=arrange(p,events)
            self.assertEqual(after['bar_assignments'][24]['continuity_reason'],'reference_edge')
            self.assertTrue(after['continuity_evidence']['qualified'])
            for k in ('opening','reference_strum','other_valid','other_hits','observations_digest'):
                self.assertEqual(after['continuity_evidence'][k],before['continuity_evidence'][k])
            proof=after['continuity_evidence']
            self.assertNotIn(25,proof['reference_strum']+proof['other_valid'])
            self.assertEqual(proof['reference_strum'],list(range(13,25)))
            self.assertEqual(len(proof['other_valid']),16)

    def test_quiet_opening_force_sweep_and_energy(self):
        p=song(24)
        notes=chords(p,range(24))
        drums(p,12,24)
        with patch.object(v22.legacy,'_choose',side_effect=lambda rows,*args:[ARP]*len(rows)):
            plan=arrange(p,notes)
        self.assertTrue(plan['continuity_evidence']['qualified'])
        self.assertEqual(swept(plan),list(range(1,25)))
        self.assertEqual(plan['bar_assignments'][0]['dynamic'],'p')
        self.assertEqual(plan['bar_assignments'][-1]['dynamic'],'f')
        self.assertEqual(plan['version'],2)

    def test_impure_opening_is_exact_legacy_fallback(self):
        p=song(20)
        events=chords(p,range(20))+chords(p,[1,2],family='piano')
        before=planned(deepcopy(p),events)
        after=arrange(p,events)
        self.assertIn('opening_purity',after['continuity_evidence']['reasons'])
        for key in before:
            if key not in ('policy_version','recognition_config_digest'):
                self.assertEqual(after[key],before[key],key)

    def test_no_splicing_across_interlude_or_uncovered_bars(self):
        p=song(20)
        interlude(p,4,8)
        plan=arrange(p,chords(p,range(20)))
        self.assertIn('opening_gap',plan['continuity_evidence']['reasons'])
        bars,rows=section_rows()
        rows[4]['valid']=False
        self.assertIn('opening_gap',continuity.qualify(bars,rows,[],[])['reasons'])

    def test_opening_first_and_both_windows_are_required(self):
        for indices in ([0],[1,2],[4,6]):
            p=song(20)
            events=chords(p,range(20))
            drums(p,min(indices),max(indices)+1)
            self.assertFalse(arrange(p,events)['continuity_evidence']['qualified'])

    def test_no_repeating_positions(self):
        p=song(16)
        for t in p['shared_analysis']['measure_textures']:
            t['attack_grid_ticks']=[120,360,600,840]
        plan=arrange(p,chords(p,range(16)))
        self.assertIn('rhythm',plan['continuity_evidence']['reasons'])

    def test_denominator_excludes_only_frozen_reference(self):
        bars,rows=section_rows()
        ref=[dict(reference_strum=True,measures=list(range(9,18)))]
        proof=continuity.qualify(bars,rows,ref,[])
        self.assertEqual(len(proof['other_valid']),11)
        self.assertIn('support',proof['reasons'])
        ref[0]['measures'].pop()
        self.assertTrue(continuity.qualify(bars,rows,ref,[])['qualified'])
        for n in range(9,21):
            rows[n]['hit']=False
        self.assertFalse(continuity.qualify(bars,rows,[],[])['qualified'])

    def test_s03_bridge_is_bounded_and_not_transitive(self):
        _,details=section_rows()
        parts=[list(range(i,i+4)) for i in range(1,21,4)]
        def drift(part):
            for n in part[1:]:
                details[n]['hit']=False
        drift(parts[2])
        def reasons():
            return [s['reason'] for s in v22._confirm(parts,details,set(),set(),OFFSETS)]
        self.assertEqual(reasons()[2],'bridge')
        details[10]['protected']=True
        self.assertIsNone(reasons()[2])
        details[10]['protected']=False
        drift(parts[3])
        self.assertEqual(reasons()[2:4],[None,None])

    def test_color_vote_at_most_once_and_original_match_kept(self):
        _,details=section_rows()
        group=[1,2,3,4]
        for n in group[1:]:
            details[n].update(hit=False,chord_match=.58,match=10)
        old=deepcopy(details)
        def decision():
            return v22._confirm([group],details,set(),set(),OFFSETS)[0]
        self.assertIn(decision()['color_vote'],group[1:])
        self.assertIsNone(decision()['reason'])
        self.assertEqual(details,old)
        details[2].update(hit=True,chord_match=1.,match=18)
        self.assertEqual(decision()['reason'],'continuous')

    def test_cadence_41_entry_42_to_44(self):
        p=song(60)
        events=chords(p,[i for i in range(60) if i!=40])
        shared=p['shared_analysis']
        drums(p,41,60)
        for t in shared['measure_textures']:
            t['kind']='block'
        shared['measure_textures'][40]['kind']='arpeggio'
        for i in range(41,44):
            shared['measure_textures'][i]['kind']='arpeggio'
            shared['harmony_windows'][i]['drum_rms']=.055
        start=40*1920
        shared['harmony_windows'][40:41]=[dict(start_tick=start+i*480,end_tick=start+(i+1)*480,
            accompaniment_rms=x,harmonic_rms=.02,drum_rms=0.,drum_ratio=0.) for i,x in enumerate((.12,.10,.07,.04))]
        plan=arrange(p,events)
        self.assertTrue(plan['continuity_evidence']['qualified'])
        rows=plan['bar_assignments']
        self.assertEqual([b['continuity_reason'] for b in rows[40:44]],['cadence']+['entry']*3)
        self.assertEqual([b['dynamic'] for b in rows[41:44]],['mf']*3)
        g=p['arrangements']['guitar']
        e,=[e for e in g['default_pattern_actions'] if e['measure']==41]
        self.assertEqual((e['kind'],e['direction'],e['action_span_ticks']),('strum','down',1920))
        self.assertTrue(all(n['end_tick']==start+1920 for n in g['notes'] if n.get('default_action_id')==e['id']))
        self.assertEqual(plan['macro_switches'],0)
        validate_effective_bindings(g)

    def test_half_bar_cadence_releases_at_first_chord_and_is_idempotent(self):
        p=song(20)
        events=chords(p,[i for i in range(20) if i!=12])
        h=p['harmony_v2']['measures'][12]
        chord=h['events'][0]
        h['events']=[dict(chord,end_at=960),dict(chord,at=960,chord_id='second')]
        a=h['start_tick']
        p['arrangements']['guitar']['notes'].append(note(a+960,section='vocal'))
        p['shared_analysis']['harmony_windows'][12:13]=[
            dict(start_tick=a+i*480,end_tick=a+(i+1)*480,accompaniment_rms=x)
            for i,x in enumerate((.12,.09,.07,.04))]
        plan=arrange(p,events)
        g=p['arrangements']['guitar']
        e,=[e for e in g['default_pattern_actions'] if e['measure']==13]
        self.assertEqual(e['action_span_ticks'],960)
        self.assertEqual({n['end_tick'] for n in g['notes'] if n.get('default_action_id')==e['id']},{a+960})
        self.assertEqual(plan,arrange(p,events))

    def test_reentry_after_drums_and_light_end(self):
        p=song(32)
        notes=chords(p,range(32))
        drums(p,12,28)
        plan=arrange(p,notes)
        for b in plan['bar_assignments'][-4:]:
            self.assertEqual(b['continuity_reason'],'return')
            self.assertIn(b['dynamic'],('p','mp'))

    def test_crossing_keep_whole_attack_and_reprepare(self):
        p=song(24)
        g=p['arrangements']['guitar']
        t=16*1920-240
        crossing=[note(t,string=s,length=duration,section='vocal',default_action_id='keep')
                  for s,duration in [(2,480),(1,120)]]
        g['notes'].extend([*crossing,note(t+720,section='vocal')])
        action=dict(id='keep',start_tick=t,action_span_ticks=480,strings=[2,1],kind='pinch',
                    note_ids=[n['id'] for n in crossing],pattern_id=ARP,measure=16)
        g.update(default_pattern_actions=[action],attack_events=[action])
        evidence=chords(p,range(24))
        protected=deepcopy(crossing)
        def run():
            plan=arrange(p,evidence)
            self.assertTrue(plan['continuity_evidence']['qualified'])
            self.assertIn(action,g['default_pattern_actions'])
            validate_effective_bindings(g)
            self.assertEqual([n for n in g['notes'] if n['id'] in action['note_ids']],protected)
            self.assertFalse(any(n['start_tick']<t+480 and t<n['end_tick'] for n in g['notes']
                                 if n.get('default_action_id','').startswith('drh_')))
            return json.dumps([plan,g['notes'],g['default_pattern_actions'],g['attack_events']],sort_keys=True)
        self.assertEqual(run(),run())

    def test_plain_crossing_note_cannot_be_lost_from_previous_bar(self):
        p=song(24)
        g=p['arrangements']['guitar']
        a=16*1920
        kept=[note(a-240,string=s,section='vocal',length=d) for s,d in ((4,600),(2,240))]
        g['notes'].extend([*kept,note(a+480,section='vocal')])
        events=chords(p,range(24))
        plan=arrange(p,events)
        self.assertTrue(all(n in g['notes'] for n in kept))
        self.assertTrue(all(e['start_tick']>=a+360 or e['start_tick']+e['action_span_ticks']<=a-240
                            for e in g['default_pattern_actions']))
        self.assertEqual(plan,arrange(p,events))

    def test_locked_group_and_full_sounding_interval_are_excluded(self):
        p=song(16)
        g=p['arrangements']['guitar']
        g['notes'].extend([note(0,string=1,section='vocal',manual_locked=True,length=720),
                           note(960,section='vocal')])
        row,_,old=next(windows(p))
        self.assertEqual(row['ranges'],[[960,1920]])
        self.assertEqual([n['start_tick'] for n in old],[960])
