from contextlib import ExitStack
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import gzip
import json
import os

import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
from accompaniment_observations_v38 import US, _support
import accompaniment_plan_v38 as shared
import accompaniment_plan_v39 as precision
import accompaniment_policy as policy
import default_guitar_realization as realization
import default_guitar_song_plan_v25 as picking
import default_guitar_windows_v22 as safe_windows
from instrumental_arrangement_v2 import _lead_rows
import piano_original_v38 as piano
from test_harmony_v2_round3 import fixture, note
import test_default_guitar_strum_replay as fixtures


def window(a, z, clock=None, **fields):
    row = dict(start_tick=a,end_tick=z,**fields)
    if clock:
        row.update(start_seconds=clock.seconds(a),end_seconds=clock.seconds(z))
    return row


def attack(clock, ident, tick, pitch=63, family='guitar', *, views=('a','b','c','d'), **proof):
    start, end = [round(clock.seconds(t)*US) for t in (tick,tick+240)]
    return dict(dict(id=ident,pitch=pitch,family=family,start_us=start,end_us=end,
                     start_tick=tick,end_tick=tick+240,views=list(views),source='other',
                     band_db=-42.,level_db=-22.,rise_db=6.,contrast_db=6.,sustain_db=-49.,
                     candidates=[[v,start,end,family,25] for v in views]),**proof)


def snapshot(clock, attacks, sections=(), windows=None):
    bars = [dict(b,measure=b['number'],style='picking',leader='guitar',
                 routes=dict(guitar=dict(mode='original_mirror'),piano=dict(mode='cross_adapt')))
            for b in clock.project['timing']['measure_timeline']]
    return dict(version=6,observations=dict(events=list(attacks),quiet_us=[]),
                plan=dict(version=3,gate=windows or [window(0,clock.total_ticks,state='active')],
                          effective_sections=list(sections),terminal_start_us=round(clock.seconds(clock.total_ticks)*US),
                          terminal_start_tick=clock.total_ticks,digest='test',bars=bars,
                          voice=[],attacks=[r['id'] for r in attacks],repeated_support=[],
                          resolved_events=[],superseded_events=[],foreground_phrases=[]))


def guitar_project(boundary, direction=('interlude','vocal'), attacks=()):
    project = fixture()
    clock = SongClock(project['accepted_vocal_project'])
    section = [window(a,z,clock,kind=k,section_id=k,section_status='analyzed_active')
               for (a,z),k in zip(((0,boundary),(boundary,clock.total_ticks)),direction)]
    project['shared_analysis']['sections'] = section
    guitar = project['arrangements']['guitar']
    guitar.update(notes=[],attack_events=[],default_pattern_actions=[],
                  default_right_hand_plan=dict(policy_version='v2.5',arpeggio_bar_count=0,bar_assignments=[]))
    project['harmony_v2'] = dict(measures=[window(0,1920,meter=[4,4],events=[
        dict(at=0,end_at=1920,frets={'5':3,'4':2,'3':0,'2':1,'1':0},root_pc=0,chord_id='c')])])
    project[shared.KEY] = snapshot(clock,[attack(clock,*row) for row in attacks],section)
    return project,clock


def piano_fixture(clock, rows, *, actions=(), gate=None, sections=(), leads=()):
    snap = snapshot(clock,rows,sections)
    if gate is None:
        gate = dict(timeline_v38=snap['plan']['gate'],rest_intervals=[],allowed_onset_intervals=[])
    bars = clock.project['timing']['measure_timeline']
    form = dict(bar_assignments=[dict(b,energy=.5,section_id='verse',measure=b['number'],vocal_ticks=0) for b in bars])
    report = dict(strum_groups=[],pre_classification_leads=[],replay=dict(evidence=dict(melody=dict(notes=[]))))
    source = SimpleNamespace(accompaniment_v38=snap,gate=gate,clock=clock,score_end_tick=clock.total_ticks,
        pure_strum_sections=[],guitar_actions_v38=list(actions),chords=[],sections=list(sections),
        actual_measure_timeline=bars,accepted_vocal_project={'events':[]},
        binding={policy.KEY:'3.9'},instrumental_arrangement_v2=report,
        harmony_v2=dict(measures=[dict(events=[]) for b in bars]),
        polyphonic_ir=dict(lead_voice=list(leads),voice_policy_version='3.3'))
    return source,form


class Boundaries(TestCase):
    def test_picking_owns_every_attack_once_on_both_sides(self):
        for direction in (('interlude','vocal'),('vocal','interlude')):
            for offset in (1,59,60,61,119,120):
                with self.subTest(direction=direction,offset=offset):
                    edge = 480+offset
                    project,_ = guitar_project(edge,direction,[(0,480,55),(1,720,60)])
                    action,played = picking._play(project,{},[(0,edge),(edge,1920)])
                    self.assertEqual([e['start_tick'] for e in action],[480,720])
                    self.assertEqual([n['source_picking_ref'] for n in played],[0,1])
                    self.assertGreaterEqual(played[0]['end_tick'],600)

    def test_both_window_paths_keep_the_real_vocal_edge(self):
        project,_ = guitar_project(451)
        g = project['arrangements']['guitar']
        g['notes'] = [note('old',3,0,start=720,end=1080,section='vocal')]
        for windows in (realization._windows,safe_windows.windows):
            with self.subTest(windows=windows.__module__):
                self.assertEqual(list(windows(project))[0][0]['ranges'],[[720,1920]])
                self.assertEqual(list(windows(project,precise=True))[0][0]['ranges'],[[451,1920]])

    def test_partial_picking_replaces_whole_auto_pluck_and_preserves_edits(self):
        project,clock = guitar_project(531,attacks=[(0,480,55),(1,600,60),(2,840,55),(3,1080,60),
                                                     (4,1320,57),(5,1560,64)])
        g = project['arrangements']['guitar']
        plan = g['default_right_hand_plan']
        plan['bar_assignments'] = [dict(measure=1,start_tick=0,end_tick=1920,ranges=[[1560,1920]],
                                        realization_kind='source_picking')]
        g['notes'] = [note('ordinary_sustain',4,2,start=360,end=540,section='interlude'),
                      note('obsolete_a',2,1,start=600,end=720,source='other'),
                      note('obsolete_b',3,0,start=600,end=720,source='other'),
                      note('locked',3,0,start=840,end=960,locked=True),
                      note('selected',2,1,start=1080,end=1200,selection_action_id='s'),
                      note('lead',2,3,start=1320,end=1440,role='instrumental_melody',verified_lead=True)]
        g['attack_events'] = [dict(id='obsolete',start_tick=600,note_ids=['obsolete_a','obsolete_b'])]
        g['default_pattern_actions'] = deepcopy(g['attack_events'])
        g['selected_pattern_actions'] = [dict(start_tick=1080,action_span_ticks=120,note_ids=['selected'])]
        gate = dict(timeline_v38=project[shared.KEY]['plan']['gate'],foreground_phrases=[])
        sections = project['shared_analysis']['sections'][:1]
        with patch('instrumental_pure_strum_v3._classify',return_value={'reasons':['sparse']}):
            picking.bridge(project,gate,dict(sections=sections))
        self.assertEqual([e['start_tick'] for e in g['default_pattern_actions']],[480,600,1560])
        self.assertTrue({'locked','selected','lead'} <= {n['id'] for n in g['notes']})
        self.assertFalse(any(n['id'].startswith('obsolete') for n in g['notes']))
        self.assertTrue(any(a<=600<z for a,z in plan['bar_assignments'][0]['ranges']))

    def test_short_instrumental_lead_survives_a_soft_edge(self):
        project,clock = guitar_project(539)
        bars = clock.project['timing']['measure_timeline']
        s = project['shared_analysis']['sections'][0]
        item = dict(id='recorded',pitch_midi=64,source_start_seconds=clock.seconds(480),
                    source_end_seconds=clock.seconds(705),section_id=s['section_id'],
                    onset_strength=.8,relative_peak=.8,voice_weight=.8)
        gate = dict(timeline_v38=[window(0,1920,state='active')])
        args = ([item],[s],[],[s],[(539,1920)],bars,clock)
        self.assertFalse(_lead_rows(*args))
        [played] = _lead_rows(*args,precision_gate=gate,soft={539})
        self.assertEqual((played['start_tick'],played['end_tick']),(480,600))
        self.assertFalse(_lead_rows(*args,precision_gate=gate,soft={539},capo_edges=[540]))
        self.assertFalse(_lead_rows(*args,precision_gate=gate,soft={539},hard=[(540,680)]))

    def test_final_gate_removes_a_draft_pick_even_if_bridge_found_no_replacement(self):
        project,clock = guitar_project(570,attacks=[(0,560,60)])
        guitar = project['arrangements']['guitar']
        snap = project[shared.KEY]
        actions,notes = picking._play(project,guitar['default_right_hand_plan'],[(570,1920)])
        self.assertEqual([n['start_tick'] for n in notes],[600])
        guitar.update(notes=notes,default_pattern_actions=actions,attack_events=deepcopy(actions))
        timeline = [window(0,360,state='active'),window(360,570,state='ambient_rest'),
                    window(570,1920,state='active')]
        gate = dict(timeline_v38=timeline,source_rest_intervals=[window(360,570,clock)],
                    quiet_us=[],terminal_start_us=2*US,foreground_phrases=[])
        with patch('instrumental_pure_strum_v3._classify',return_value={'reasons':['sparse']}):
            picking.bridge(project,gate,dict(sections=project['shared_analysis']['sections'][:1]))
        self.assertEqual(len(guitar['default_pattern_actions']),1)
        with self.assertRaisesRegex(ValueError,'最终门控'):
            picking.verify_picking(guitar,snap,gate,clock)
        valid = picking.picking_validator(guitar,snap,gate,clock)
        shared.filter_guitar(guitar,timeline,precision_gate=gate,picking_valid=valid)
        picking.refresh_picking_ranges(guitar)
        self.assertEqual([guitar[k] for k in ('notes','attack_events','default_pattern_actions')],[[],[],[]])
        self.assertEqual(guitar['default_right_hand_plan']['picking_ranges'],[])

    def test_both_windows_and_instrumental_stage_respect_the_same_complete_pluck(self):
        from instrumental_arrangement_v2 import _protection
        project,clock = guitar_project(960,('vocal','interlude'))
        guitar = project['arrangements']['guitar']
        guitar.update(guitar_voice_plan={'articulation':{'locked_ids':['articulation']}},
                      initial_companion_register_protection={'pitch_locks':{'pitch_lock':55}})
        guitar['notes'] = [note('draft',3,0,start=0,end=120,section='vocal'),
                           note('articulation',3,0,start=240,end=360,section='vocal'),
                           note('other_string',4,2,start=240,end=425,section='vocal'),
                           note('pitch_lock',3,0,start=600,end=720,section='vocal'),
                           note('draft_after',3,0,start=840,end=960,section='vocal'),
                           note('manual',3,0,start=1080,end=1200,section='interlude',manual=True),
                           note('review',3,0,start=1320,end=1440,section='interlude',reviewed=True),
                           note('instrumental_other',3,0,start=1560,end=1680,section='interlude')]
        _,ticks = picking.hard_protection(project)
        self.assertEqual(ticks,{240,600,1080,1320})
        for loader in (realization._windows,safe_windows.windows):
            [entry] = list(loader(project,precise=True))
            self.assertEqual(entry[0]['ranges'],[[0,240],[425,600],[720,960]])
            self.assertEqual([n['id'] for n in entry[2]],['draft','draft_after'])
        _,_,_,fixed,replaced,manual = _protection(project,clock,project['shared_analysis']['sections'][1:])
        self.assertTrue({'manual','review','pitch_lock','other_string'}<={n['id'] for n in fixed})
        self.assertEqual([n['id'] for n in replaced],['instrumental_other'])
        self.assertIn((240,425),manual)

    def test_locked_valid_pick_can_be_verified_inside_its_own_protection_range(self):
        project,clock = guitar_project(480,attacks=[(0,600,60)])
        guitar = project['arrangements']['guitar']
        snap = project[shared.KEY]
        actions,notes = picking._play(project,guitar['default_right_hand_plan'],[(480,1920)])
        notes[0]['manual'] = True
        guitar.update(notes=notes,default_pattern_actions=actions,attack_events=deepcopy(actions))
        barriers,ticks = picking.protected_plucks(project)
        self.assertIn(600,ticks)
        gate = dict(timeline_v38=snap['plan']['gate'])
        picking.verify_picking(guitar,snap,gate,clock,protection=barriers,fixed_ticks=ticks)


class Evidence(TestCase):
    def setUp(self):
        self.clock = SongClock(fixture(3)['accepted_vocal_project'])
        self.bars = self.clock.project['timing']['measure_timeline']

    def test_overlapping_clusters_restore_both_original_instrument_labels(self):
        c = self.clock
        for family in ('guitar','piano'):
            with self.subTest(family=family):
                rows = [attack(c,0,480,family='strings_ensemble',views=('a','b')),
                        attack(c,1,483,family='strings_ensemble',views=('a','c')),
                        attack(c,2,486,family='strings_ensemble',views=('a','d')),
                        attack(c,3,480,79,'strings_ensemble'),
                        attack(c,4,480,72,'wind_brass')]
                for row,view in zip(rows[:3],('b','c','b')):
                    row['candidates'][-1] = [view,row['start_us'],row['end_us'],family,0]
                snap = snapshot(c,rows)
                resolved,suppressed = precision.resolve(snap['observations'],c,[],self.bars,None)
                snap['plan'].update(resolved_events=resolved,superseded_events=suppressed)
                actual = list(precision.event_rows(snap,c))
                self.assertEqual({n['pitch']:n['family'] for n in actual},
                                 {63:family,72:'wind_brass',79:'strings_ensemble'})
                self.assertEqual(resolved[0]['family_views'][family],['b','c'])
                self.assertEqual(shared.core(actual,precise=True)['routes'][family]['covered_weight'],3)
                self.assertEqual([r['family'] for r in snap['observations']['events'][:3]],['strings_ensemble']*3)
                self.assertEqual(precision.resolve(dict(events=rows[::-1]),c,[],self.bars,None),(resolved,suppressed))

    def test_single_view_requires_a_measured_peak(self):
        c = self.clock
        row = attack(c,0,480,family='organ')
        row['candidates'][-1][-2] = 'piano'
        [without_peak],superseded = precision.resolve(dict(events=[row]),c,[],self.bars,None)
        self.assertEqual((without_peak['family'],without_peak['views'],superseded),('organ',['a','b','c'],[]))
        [candidate],_ = precision.resolve(dict(events=[row]),c,[dict(time_us=row['start_us'],
               drum_ratio=.2,prominence=1.5,reexcitation=1.0)],self.bars,None)
        self.assertEqual(candidate['family'],'piano')

    def test_repeated_weak_notes_need_two_matching_anchors_and_meter(self):
        c = self.clock
        for family in ('guitar','piano'):
            with self.subTest(family=family):
                verified = [attack(c,i,t,p,family,verified=True) for i,(t,p) in enumerate([
                    (0,48),(240,55),(480,63),(1920,48),(2160,55),(3840,48)])]
                weak = attack(c,8,2400,63,family,band_db=-53,level_db=-27,rise_db=2.2,contrast_db=3.7)
                drum = dict(weak,id=9,family='drums')
                other = dict(weak,id=10,start_tick=4320)
                self.assertEqual([r['id'] for r in precision.repeated_support([weak,drum,other],verified,self.bars)],[8])
                self.assertEqual(list(precision.repeated_support([weak],
                    [dict(r,verified=False) if r['id'] in (1,4) else r for r in verified],self.bars)),[])
                different = [dict(b,meter=[3,4]) if i==1 else b for i,b in enumerate(self.bars)]
                self.assertEqual(list(precision.repeated_support([weak],verified,different)),[])

    def test_mixed_labels_do_not_turn_one_guitar_vote_into_four(self):
        c = self.clock
        original = attack(c,0,480,rise_db=.3)
        for candidate,family in zip(original['candidates'],('guitar','strings_ensemble','wind_brass','organ')):
            candidate[3] = family
        snap = snapshot(c,[original])
        resolved,suppressed = precision.resolve(snap['observations'],c,[],self.bars,None)
        snap['plan'].update(resolved_events=resolved,superseded_events=suppressed)
        [actual] = precision.event_rows(snap,c)
        self.assertEqual((actual['family'],actual['views']),('guitar',['a']))
        self.assertEqual(list(precision._attacks([actual],[])),[])

    def test_short_target_label_cannot_replace_a_verified_string(self):
        c = self.clock
        original = attack(c,0,480,72,'strings_ensemble',rise_db=9)
        original['candidates'][-1][2:4] = [original['start_us']+30_000,'guitar']
        snap = snapshot(c,[original])
        resolved,suppressed = precision.resolve(snap['observations'],c,[dict(time_us=original['start_us'],
            drum_ratio=.1,prominence=3.,reexcitation=1.2)],self.bars,None)
        snap['plan'].update(resolved_events=resolved,superseded_events=suppressed)
        [row] = precision.event_rows(snap,c)
        self.assertEqual((row['family'],row['views']),('strings_ensemble',['a','b','c']))
        self.assertEqual([r['family'] for r in precision._attacks([row],[])],['strings_ensemble'])
        self.assertFalse(precision.background_duplicate(original,[row],{0}))
        phantom = dict(row,family='guitar',views=['a'],end_us=row['start_us']+30_000)
        self.assertFalse(precision.background_duplicate(original,[phantom],{0}))

    def test_staggered_short_votes_do_not_invent_a_valid_attack_duration(self):
        c = self.clock
        raw = [attack(c,0,480,72,'strings_ensemble',views=('a','b','c')),
               attack(c,1,480,72,'guitar',views=('a',)),attack(c,2,510,72,'guitar',views=('d',))]
        for r in raw[1:]:
            r['candidates'][0][2] = r['start_us']+30_000
        [chosen],_ = precision.resolve(dict(events=raw),c,[],self.bars,None)
        self.assertEqual(chosen['family'],'strings_ensemble')
        self.assertEqual(chosen['family_views']['guitar'],['a','d'])
        self.assertEqual(chosen['family_attacks'],[])

    def test_core_deduplicates_same_pitch_across_grid_boundaries(self):
        c = self.clock
        a = attack(c,0,147,72,'strings_ensemble')
        b = attack(c,1,153,72,'strings_ensemble')
        self.assertEqual(shared.core([a,b])['routes']['guitar']['core_weight'],6)
        self.assertEqual(shared.core([a,b],precise=True)['routes']['guitar']['core_weight'],3)

    def test_weak_octave_relaxation_requires_an_independent_attack(self):
        c = self.clock
        low = attack(c,0,480,55,band_db=-34.,level_db=-30.,rise_db=9.)
        high = attack(c,1,480,67,band_db=-57.5,level_db=-30.,rise_db=9.)
        self.assertEqual([r['id'] for r in precision._attacks([low,high],[])],[0])
        self.assertEqual([r['id'] for r in precision._attacks([low,dict(high,rise_db=13.)],[])],[0,1])

    def test_raw_timeline_rounds_only_once_at_the_half_grid(self):
        c = self.clock
        r = attack(c,0,179.6)
        r['start_tick'] = 180
        legacy = shared._timeline(c,[r])
        revised = precision.limit_at_start(shared._timeline(c,[r],precise=True),[r],c)
        self.assertFalse(shared.allowed(legacy,179.6))
        self.assertTrue(shared.allowed(revised,179.6))
        self.assertEqual(precision.onset_slot(dict(timeline_v38=revised),c,r['start_us'],120),120)

    def test_measured_rhythm_can_confirm_a_mixed_bar_or_bridge_a_picking_gap(self):
        from default_guitar_song_plan_v24 import smooth
        def planned(rows, kinds):
            assignments = [dict(measure=i+1,start_tick=1920*i,end_tick=1920*(i+1),
                                ranges=[[1920*i,1920*(i+1)]],guitar_observed=True,
                                realization_kind=kind,pattern_id='pattern') for i,kind in enumerate(kinds)]
            details = {i+1:dict(dict(valid=True,ge2=6,ge3=1,r2=.45,r3=.1,onsets=[240,360],rms=.05,
                                    guitar_count=18,guitar_share=.59,chord_match=.88,slots=[240,360,600,720],
                                    strong_drums=False,piano_share=.25),**fields) for i,fields in enumerate(rows)}
            routes = [dict(start_tick=1920*i,style='picking',leader='guitar',routes=dict(guitar=dict(
                            mode='synthesis',coverage=coverage))) for i,coverage in enumerate((.54,.4,.53))]
            return smooth(assignments,details,dict(version=3,bars=routes,gate=[]))
        sweep = planned([{},dict(rms=.037),{}],['transcribed_strum','template','transcribed_strum'])
        self.assertEqual(sweep[1]['reason'],'adjacent_chord_clusters')
        picking_rows = planned([{},dict(ge2=3,guitar_share=.43),{}],['template']*3)
        self.assertEqual([p['reason'] for p in picking_rows],['verified_guitar_pattern','between_picking',
                                                           'verified_guitar_pattern'])

    def test_real_measured_quiet_noise_and_drum_are_not_weak_high_notes(self):
        c = self.clock
        high = attack(c,0,480,67,band_db=-53.,level_db=-26.,contrast_db=6.8,rise_db=5.)
        wrong = [dict(high,id=1,contrast_db=2.1),dict(high,id=2,pitch=48),dict(high,id=3,views=['a']),
                 dict(high,id=4,family='drums'),dict(high,id=5,rise_db=-3.)]
        self.assertEqual([r['id'] for r in precision._attacks([high,*wrong],[])],[0])
        rate = 16_000
        t = np.arange(rate)/rate
        rng = np.random.default_rng(19)
        noise = rng.normal(0,.04,rate)
        drum = np.where(t>=.5,np.exp(-65*(t-.5))*(.4*np.sin(2*np.pi*70*t)+noise),0)
        wind = noise + .08*np.sin(2*np.pi*19*t)
        with TemporaryDirectory() as folder:
            for signal in (drum,wind,np.zeros(rate)):
                path = Path(folder)/'track.wav'
                sf.write(path,signal,rate)
                with sf.SoundFile(path) as f:
                    proof = _support(f,0.,dict(start=.5,end=.75,pitch=67))
                self.assertEqual(list(precision._attacks([dict(high,**proof)],[])),[],proof)


class GatesAndPiano(TestCase):
    def setUp(self):
        self.clock = SongClock(fixture(2)['accepted_vocal_project'])

    def test_raw_slot_can_move_off_ringout_but_cannot_cross_true_silence(self):
        c = self.clock
        timelines = [window(0,520,state='active'),window(520,620,state='ringout'),window(620,900,state='active'),
                     window(900,1000,state='ambient_rest'),window(1000,1920,state='active')]
        gate = dict(timeline_v38=timelines,terminal_start_us=round(c.seconds(1200)*US))
        us = lambda t: round(c.seconds(t)*US)
        self.assertEqual(precision.onset_slot(gate,c,us(626),600),720)
        self.assertIsNone(precision.onset_slot(gate,c,us(998),960))
        self.assertIsNone(precision.onset_slot(gate,c,us(1200),1200))
        self.assertIsNone(precision.onset_slot(gate,c,us(625),600,cuts=[700]))
        gate['quiet_us'] = [[us(623),us(630)]]
        self.assertIsNone(precision.onset_slot(gate,c,us(626),600))

    def test_strum_projection_keeps_the_measured_attack_once(self):
        from strum_transcription_solver import project
        c = self.clock
        a = attack(c,0,626,55)
        b = attack(c,1,998,64)
        gate = dict(timeline_v38=[window(0,620,state='ringout'),window(620,900,state='active'),
                                  window(900,1000,state='ambient_rest'),window(1000,1920,state='active')])
        peaks = [{'time_us':row['start_us']} for row in (a,b)]
        with patch('strum_transcription_solver.events',return_value=[dict(n,program=25) for n in (a,b)]):
            slots = project(dict(peaks=peaks),c,gate=gate)
        self.assertEqual(list(slots),[720])
        self.assertEqual(slots[720]['notes'][0][1]['start_us'],a['start_us'])
        self.assertEqual(slots[720]['peaks'],[(0,peaks[0])])

    def test_microholes_restore_only_active_measured_pitched_notes(self):
        c = self.clock
        sid = 'one'
        s = window(0,1920,c,kind='interlude',section_id=sid,section_status='analyzed_active')
        w = lambda a,z: window(a,z,c,section_id=sid)
        tiny, lead, real_rest, long = w(240,390),w(480,620),w(840,970),w(1000,1600)
        raw = dict(rest_intervals=[real_rest],ringout_intervals=[tiny,long,w(1670,1800)],
                   lead_opened_intervals=[lead],allowed_onset_intervals=[s],texture_onset_intervals=[s])
        rows = [attack(c,0,275),attack(c,1,510,65,'piano'),attack(c,2,895),attack(c,3,1250),
                attack(c,4,1700,rise_db=-3)]
        snap = snapshot(c,rows,[s])
        gate = shared.combine(raw,snap,c,dict(sections=[s]))
        self.assertTrue(shared.allowed(gate['timeline_v38'],275))
        self.assertTrue(shared.allowed(gate['timeline_v38'],510))
        self.assertFalse(shared.allowed(gate['timeline_v38'],895,True))
        self.assertFalse(shared.allowed(gate['timeline_v38'],1250,True))
        self.assertFalse(shared.allowed(gate['timeline_v38'],1700,True))

    def test_empty_microhole_stays_closed_even_between_two_good_attacks(self):
        c = self.clock
        s = window(0,1920,c,kind='interlude',section_id='one',section_status='analyzed_active')
        hole = window(480,720,c,section_id='one')
        raw = dict(rest_intervals=[],ringout_intervals=[hole],lead_opened_intervals=[],
                   allowed_onset_intervals=[s],texture_onset_intervals=[s])
        snap = snapshot(c,[attack(c,0,360),attack(c,1,760)],[s])
        gate = shared.combine(raw,snap,c,dict(sections=[s]))
        self.assertFalse(shared.allowed(gate['timeline_v38'],600,True))

    def test_protocol_six_piano_has_no_gate_admission_bypass(self):
        c = self.clock
        rows = [attack(c,0,480,63,'piano',band_db=-68.,level_db=-25.15),
                attack(c,1,720,65,'guitar',end_us=round(c.seconds(720)*US)+26_000),
                attack(c,2,960,67,'piano')]
        bars = c.project['timing']['measure_timeline']
        t = [window(0,c.total_ticks,state='active')]
        old,_ = piano.extract_keys(rows,c,bars,t,{2})
        precise,_ = piano.extract_keys(rows,c,bars,t,{2},precision_gate={'timeline_v38':t})
        self.assertEqual([r['id'] for r in old],[0,1,2])
        self.assertEqual([r['id'] for r in precise],[2])

    def test_piano_uses_actual_time_and_local_rise_for_each_repeat(self):
        c = self.clock
        rows = [attack(c,0,120,61,'piano',band_db=-25.,sustain_db=-25.,end_us=round(c.seconds(1700)*US)),
                attack(c,1,720,61,'piano',band_db=-46.,rise_db=3.69),
                attack(c,2,1200,61,'piano',band_db=-50.,rise_db=4.94),
                attack(c,3,1440,61,'piano',band_db=-51.,rise_db=-1.),
                attack(c,4,1800,61,'piano',band_db=-52.,rise_db=4.)]
        gate = dict(timeline_v38=[window(0,c.total_ticks,state='active')])
        accepted = set(range(len(rows)))
        old,_ = piano.extract_keys(rows,c,c.project['timing']['measure_timeline'],gate['timeline_v38'],accepted)
        new,decisions = piano.extract_keys(rows,c,c.project['timing']['measure_timeline'],gate['timeline_v38'],accepted,
                                           precision_gate=gate)
        self.assertEqual([r['id'] for r in old],[0])
        self.assertEqual([r['id'] for r in new],[0,1,2,4])
        self.assertEqual(decisions,[dict(reason='sustain',ref=3,owner=2,tick=1440)])

    def test_guitar_transfer_keeps_uncovered_attack_in_same_vocal_span(self):
        c = self.clock
        rows = [attack(c,0,480),attack(c,1,720,65),attack(c,2,960,67)]
        snap = snapshot(c,rows)
        a = dict(id='pick',start_tick=480,action_span_ticks=480,pitches=[63],velocities=[66],
                 realization_kind='source_picking',evidence_refs=[0],strings=[2])
        gate = dict(timeline_v38=snap['plan']['gate'],rest_intervals=[],allowed_onset_intervals=[])
        form = dict(bar_assignments=[dict(b,energy=.5,section_id='verse',measure=b['number'])
                                     for b in c.project['timing']['measure_timeline']])
        source = SimpleNamespace(accompaniment_v38=snap,gate=gate,clock=c,score_end_tick=c.total_ticks,
            pure_strum_sections=[],guitar_actions_v38=[a],chords=[],sections=[],accepted_vocal_project={'events':[]})
        old,_ = piano.material(SimpleNamespace(**dict(vars(source),accompaniment_v38=dict(snap,version=5))),deepcopy(form))
        new,_ = piano.material(source,deepcopy(form))
        self.assertEqual([n['on_tick'] for n in old],[480])
        self.assertEqual([(n['on_tick'],n['source_id']) for n in new],
                         [(480,'action/pick'),(720,'observation/1'),(960,'observation/2')])

    def test_capo_snap_does_not_transfer_the_same_observation_in_next_bar(self):
        c = self.clock
        r = attack(c,0,1900,63)
        action = dict(id='before_capo',start_tick=1800,action_span_ticks=120,pitches=[63],
                      realization_kind='source_picking',evidence_refs=[0])
        source,form = piano_fixture(c,[r,attack(c,1,2160,65)],actions=[action])
        self.assertEqual(precision.onset_slot(source.gate,c,r['start_us'],1920,cuts=[1920]),1800)
        notes,_ = piano.material(source,form)
        self.assertEqual([(n['on_tick'],n['source_id']) for n in notes],
                         [(1800,'action/before_capo'),(2160,'observation/1')])

    def test_strum_only_owns_its_actual_window_in_a_mixed_bar(self):
        c = self.clock
        action = dict(id='sweep',start_tick=480,action_span_ticks=240,pitches=[48,60,64],
                      realization_kind='transcribed_strum',strum_window=[240,960],evidence_refs=['pitch/0'])
        source,form = piano_fixture(c,[attack(c,0,720,67),attack(c,1,1200,65)],actions=[action])
        notes,_ = piano.material(source,form)
        self.assertEqual({n['on_tick'] for n in notes},{480,1200})
        self.assertEqual({n['source_id'] for n in notes},{'action/sweep','observation/1'})

    def test_recovered_sweep_rhythm_takes_over_a_sparse_keyboard_route(self):
        c = self.clock
        sweeps = [dict(id=f'sweep{t}',start_tick=t,action_span_ticks=480,pitches=[48,60,64],
                       realization_kind='transcribed_strum',strum_window=[0,1920]) for t in range(0,1920,480)]
        source,form = piano_fixture(c,[attack(c,0,0,75,'piano')],actions=sweeps)
        shared_plan = source.accompaniment_v38['plan']
        shared_plan['bars'][0]['routes']['piano']['mode'] = 'original_mirror'
        legacy,_ = piano.material(source,deepcopy(form))
        self.assertEqual([(n['on_tick'],n['pitch_midi']) for n in legacy],[(0,75)])
        shared_plan['harmonic_activity'] = [window(480,1440)]
        notes,_ = piano.material(source,form)
        self.assertEqual({n['on_tick'] for n in notes},{0,480,960,1440})
        self.assertEqual(form['bar_assignments'][0]['source_channel'],'guitar_strum')

    def test_piano_transfers_a_bound_vocal_sweep_under_the_interlude_lyric_tail(self):
        from audit_piano_v2 import gate_errors
        c = self.clock
        section = window(360,1440,c,section_id='bridge',kind='interlude')
        active = window(960,1440,c,section_id='bridge')
        gate = dict(timeline_v38=[window(0,c.total_ticks,state='active')],rest_intervals=[],ringout_intervals=[],
                    lead_opened_intervals=[],allowed_onset_intervals=[active],texture_onset_intervals=[active])
        sweep = dict(id='entry',start_tick=480,action_span_ticks=240,pitches=[48,60,64],
                     pattern_id='TRANSCRIBED_STRUM',realization_kind='transcribed_strum')
        source,form = piano_fixture(c,[],actions=[sweep],gate=gate,sections=[section])
        source.pure_strum_sections = [section]
        self.assertEqual(piano.material(source,deepcopy(form))[0],[])
        source.instrumental_arrangement_v2['vocal_strum_transitions'] = [
            dict(section_id='bridge',incoming=[240,840],action_ids=['entry'])]
        notes,_ = piano.material(source,deepcopy(form))
        self.assertEqual({(n['on_tick'],n['vocal_strum_entry']) for n in notes},{(480,'bridge')})
        played = [dict(n,id=f'p{i}',sound_end_tick=n['written_end_tick']) for i,n in enumerate(notes)]
        with patch('piano_v2_stage.verify_strum_snapshot'):
            self.assertEqual(gate_errors(source,played),[])
            bad = dict(played[0],vocal_strum_entry='unrelated')
            self.assertIn('unbound_vocal_entry',gate_errors(source,[bad])[0]['reasons'])
            wrong_section = dict(played[0],section_id='unrelated')
            self.assertIn('section_id',gate_errors(source,[wrong_section])[0]['reasons'])
        gate['timeline_v38'] = [window(0,720,state='ambient_rest'),window(720,c.total_ticks,state='active')]
        self.assertEqual(piano.material(source,deepcopy(form))[0],[])

    def test_adjacent_transferred_keys_merge_weak_reattacks_and_keep_a_real_one(self):
        c = self.clock
        rows = [attack(c,0,480,68),attack(c,1,600,68,rise_db=.82),
                attack(c,2,720,68,rise_db=7.4),attack(c,3,1200,53),attack(c,4,1320,53,rise_db=-.39)]
        pick = dict(id='pick',start_tick=480,action_span_ticks=120,pitches=[68],
                    realization_kind='source_picking',evidence_refs=[0])
        source,form = piano_fixture(c,rows,actions=[pick])
        notes,decisions = piano.material(source,form)
        self.assertEqual([(n['on_tick'],n['pitch_midi']) for n in notes],[(480,68),(720,68),(1200,53)])
        self.assertEqual([n['source_refs'] for n in notes],[[0,1],[2],[3,4]])
        self.assertEqual([d['ref'] for d in decisions if d['reason']=='transfer_sustain'],[1,4])

    def test_lead_only_transfer_requires_a_verified_event_and_audit_checks_it(self):
        from audit_piano_v2 import gate_errors
        c = self.clock
        s = window(0,1920,c,section_id='instrument',kind='interlude')
        lead_gate = window(360,720,c,section_id=s['section_id'])
        gate = dict(timeline_v38=[window(0,360,state='active'),window(360,720,state='lead_only'),
                                  window(720,c.total_ticks,state='active')],rest_intervals=[],ringout_intervals=[],
                    lead_opened_intervals=[lead_gate],allowed_onset_intervals=[s],texture_onset_intervals=[s],
                    terminal_start_us=round(c.seconds(c.total_ticks)*US))
        rows = [attack(c,0,480,67)]
        ir = dict(event_id='independent',family='wind_brass',pitch_midi=67,section_id=s['section_id'],
                  start_seconds=c.seconds(480),end_seconds=c.seconds(720),verified_attack=True)
        source,form = piano_fixture(c,rows,gate=gate,sections=[s])
        self.assertEqual(piano.material(source,deepcopy(form))[0],[])
        source.polyphonic_ir['lead_voice'] = [ir]
        [n],_ = piano.material(source,deepcopy(form))
        self.assertEqual(n['verified_lead_ref'],'independent')
        played = dict(n,id='p1',sound_end_tick=n['written_end_tick'])
        with patch('piano_v2_stage.verify_strum_snapshot'):
            self.assertEqual(gate_errors(source,[played]),[])
            self.assertIn('unbound_lead_only',gate_errors(source,[dict(played,verified_lead_ref='false')])[0]['reasons'])

    def test_piano_lead_snaps_to_active_grid_and_survives_an_unrelated_original_key(self):
        from piano_v2_arrange import build_candidates
        c = self.clock
        s = window(0,1920,c,section_id='instrument',kind='interlude')
        gate = dict(timeline_v38=[window(0,620,state='ringout'),window(620,c.total_ticks,state='active')],
                    rest_intervals=[],ringout_intervals=[window(0,620,c,section_id=s['section_id'])],
                    allowed_onset_intervals=[s],texture_onset_intervals=[s])
        def lead(ident,t,pitch):
            return dict(event_id=ident,family='wind_brass',section_id=s['section_id'],verified_attack=True,
                        pitch_midi=pitch,start_seconds=c.seconds(t),end_seconds=c.seconds(t+360))
        source,form = piano_fixture(c,[],gate=gate,sections=[s],leads=[lead('retain',626,75),lead('same_touch',1080,76)])
        form['bar_assignments'][0].update(source_channel='guitar_picking',thin=False,form='verse',arch=.5)
        transferred = [dict(on_tick=t,written_end_tick=t+120,key_up_tick=t+120,pitch_midi=p,hand='right',
                            origin='guitar_picking',source_id='observation/'+str(t),voice_role='transfer',measure=1)
                       for t,p in ((720,63),(1080,76))]
        with (patch('piano_v2_arrange.plan_form',return_value=form),
              patch('piano_original_v38.material',return_value=(transferred,[]))):
            notes,_,decisions = build_candidates(source)
        self.assertIn(('retain',720),[(n.get('source_id'),n['on_tick']) for n in notes])
        self.assertIn(('same_touch','source_replacement'),[(r['source_id'],r['reason']) for r in decisions])


class HarmonicDropout(TestCase):
    def setup_energy(self):
        voice = fixture(6)['accepted_vocal_project']
        voice['vocal_cleanup_v38'] = dict(record=dict(decisions=[]))
        clock = SongClock(voice)
        levels = (.16,.18,.15,.17)
        chroma = [.38,.03,.02,.04,.13,.01,.02,.20,.06,.04,.03,.04]
        waves = [window(t,t+480,clock,harmonic_rms=levels[i%4],accompaniment_rms=.26,drum_ratio=.58,
                        below_harmonic_analysis_energy_floor=False,harmonic_mid_chroma=chroma,
                        selected=dict(name='C',pitch_classes=[0,4,7]))
                 for i,t in enumerate(range(0,clock.total_ticks,480))]
        local = dict(harmony_windows=waves,sections=[window(0,clock.total_ticks,clock,kind='vocal')])
        peaks = [dict(time_us=round(clock.seconds(t+240)*US),strength=2.1,prominence=1.6,drum_ratio=.85,
                      reexcitation=1.16) for t in range(0,clock.total_ticks,480)]
        attacks = [attack(clock,0,1920,55),attack(clock,1,7680,64)]
        return voice,clock,local,peaks,attacks

    def test_protocol_six_recovers_sustained_harmonics_when_pitch_tracking_drops_out(self):
        voice,clock,local,peaks,attacks = self.setup_energy()
        record = dict(events=attacks,quiet_us=[])
        old = shared.build(voice,local,record,dict(peaks=peaks))
        new = shared.build(voice,local,record,dict(peaks=peaks),precise=True)
        self.assertFalse(shared.allowed(old['gate'],4320))
        self.assertEqual(new['attacks'],[0,1])
        self.assertTrue(all(shared.allowed(new['gate'],t) for t in range(1920,7680,120)))
        self.assertFalse(shared.allowed(new['gate'],0))
        self.assertFalse(shared.allowed(new['gate'],clock.total_ticks-120))
        self.assertEqual(new['harmonic_activity'],[window(2040,7680)])

    def test_cadence_and_quiet_keep_their_closed_time_even_with_repeated_peaks(self):
        _,clock,local,peaks,attacks = self.setup_energy()
        quiet = [tuple(round(clock.seconds(t)*US) for t in (5760,6240))]
        for row,rms in zip(local['harmony_windows'][8:12],(.20,.18,.14,.10),strict=True):
            row.update(harmonic_rms=rms,accompaniment_rms=rms,drum_ratio=.13)
        baseline = shared._timeline(clock,attacks,peaks,quiet,precise=True)
        activity = precision.harmonic_activity(baseline,local,clock,attacks,peaks,quiet,clock.total_ticks)
        new = precision.apply_harmonic_activity(baseline,activity)
        self.assertFalse(any(shared.allowed(new,t) for t in range(3840,5760,120)))
        self.assertFalse(any(shared.allowed(new,t) for t in range(5760,6240,120)))

    def test_drum_wind_static_harmony_and_terminal_do_not_open_missing_pitch(self):
        _,clock,local,peaks,attacks = self.setup_energy()
        baseline = shared._timeline(clock,attacks,peaks,precise=True)
        for case in ('drums','wind','static','terminal'):
            with self.subTest(case=case):
                revised = deepcopy(local)
                observed = peaks
                end = clock.total_ticks
                if case=='drums':
                    for w in revised['harmony_windows']:
                        w['drum_ratio'] = .89
                elif case=='wind':
                    for w in revised['harmony_windows']:
                        w['harmonic_rms'] = .002
                elif case=='static':
                    observed = []
                else:
                    end = 2160
                self.assertEqual(precision.harmonic_activity(baseline,revised,clock,attacks,observed,(),end),[])

    def test_unpitched_percussion_does_not_open_vocal_or_empty_instrumental_windows(self):
        from strum_transcription_solver import project
        _,clock,local,peaks,attacks = self.setup_energy()
        baseline = shared._timeline(clock,attacks,peaks,precise=True)
        for case in ('flat pitch evidence','empty section','empty texture'):
            with self.subTest(case=case):
                trial = deepcopy(local)
                if case=='flat pitch evidence':
                    for w in trial['harmony_windows']:
                        w['decoding_chroma'] = w['harmonic_mid_chroma']
                        w['harmonic_mid_chroma'] = [1/12]*12
                elif case=='empty section':
                    trial['sections'] = [window(1920,7680,kind='interlude',section_status='analyzed_empty')]
                else:
                    trial['measure_textures'] = [window(1920,7680,section='interlude',kind='analyzed_empty')]
                rescued = precision.harmonic_activity(baseline,trial,clock,attacks,peaks,(),clock.total_ticks)
                self.assertEqual(rescued,[])
                with patch('strum_transcription_solver.events',return_value=[]):
                    slots = project(dict(peaks=peaks),clock,gate=dict(timeline_v38=baseline))
                self.assertFalse(any(2040<=t<7680 for t in slots))
                ghost = dict(id='noise',start_tick=3840,action_span_ticks=120,pitches=[48,60,64],
                             realization_kind='transcribed_strum')
                src,form = piano_fixture(clock,[],actions=[ghost],gate=dict(timeline_v38=baseline,rest_intervals=[],
                                                                            allowed_onset_intervals=[]))
                self.assertEqual(piano.material(src,form)[0],[])

    def test_steady_decay_across_measure_boundaries_never_recovers_the_gap(self):
        voice,clock,local,peaks,attacks = self.setup_energy()
        baseline = shared._timeline(clock,attacks,peaks,precise=True)
        for i,w in enumerate(local['harmony_windows']):
            w['harmonic_rms'] = .18-.001*i
        for n,d in ((2,4),(3,4),(4,4),(6,8)):
            with self.subTest(meter=(n,d)):
                width = 1920*n//d
                voice['timing']['measure_timeline'] = [window(t,t+width,clock,number=i+1,meter=[n,d])
                                                       for i,t in enumerate(range(0,clock.total_ticks,width))]
                self.assertEqual(precision.harmonic_activity(baseline,local,clock,attacks,peaks,(),clock.total_ticks),[])

    def test_a_quiet_fade_cannot_claim_the_preceding_loud_beats(self):
        _,clock,local,peaks,attacks = self.setup_energy()
        baseline = shared._timeline(clock,attacks,peaks,precise=True)
        for w,rms in zip(local['harmony_windows'][10:16],(.18,.16,.12,.08,.04,.02),strict=True):
            w['harmonic_rms'] = rms
        activity = precision.harmonic_activity(baseline,local,clock,attacks,peaks,(),clock.total_ticks)
        self.assertTrue(any(r['start_tick']<=5400<r['end_tick'] for r in activity))
        self.assertFalse(any(r['start_tick']<=6720<r['end_tick'] for r in activity))


class StrumRestart(TestCase):
    def test_only_v25_passes_a_confirmed_quiet_window_before_restart(self):
        from strum_interlude_v37 import _partners
        def bar(a,z,stop=False,kind='transcribed_strum'):
            return dict(start_tick=a,end_tick=z,ranges=[[a,z]],realization_kind=kind,confirmed_stop=stop)
        first,stop,right = bar(0,1920),bar(1920,3840,True),bar(5760,7680)
        timeline = [window(0,1920,state='active'),window(1920,3840,state='ringout'),window(3840,7680,state='active')]
        plan = dict(policy_version='v2.5',bar_assignments=[first,stop,right])
        self.assertEqual(_partners(plan,3840,5760,timeline=timeline,max_gap=3840),(first,right))
        self.assertIsNone(_partners(dict(plan,policy_version='v2.4'),3840,5760,timeline=timeline,max_gap=3840))
        self.assertIsNone(_partners(plan,3840,5760,timeline=[window(0,7680,state='active')],max_gap=3840))
        self.assertIsNone(_partners(plan,3840,5760,timeline=timeline,max_gap=960))
        partial = dict(stop,ranges=[[1920,2880]])
        half_closed = [window(0,1920,state='active'),window(1920,2880,state='ringout'),
                       window(2880,7680,state='active')]
        self.assertIsNone(_partners(dict(plan,bar_assignments=[first,partial,right]),3840,5760,
                                    timeline=half_closed,max_gap=3840))
        for changed in ([dict(first,realization_kind='source_picking'),stop,right],[first,stop,dict(right,confirmed_stop=True)]):
            self.assertIsNone(_partners(dict(plan,bar_assignments=changed),3840,5760,timeline=timeline,max_gap=3840))

    def test_real_solver_restarts_after_a_pause_only_with_a_strong_first_sweep(self):
        from test_strum_transcription_v37 import ShortInterlude
        example = ShortInterlude()
        for first_peak in (True,False):
            with self.subTest(first_peak=first_peak):
                data = example.fixture()
                p,s,_,gate,g,bars,clock,_,fixed,full,_,handoff = data
                first = bars[0]
                bars[:]=[dict(first,end_tick=960,meter=[2,4]),dict(first,number=2,start_tick=960,meter=[2,4]),
                         *(dict(b,number=b['number']+1) for b in bars[1:])]
                first_plan,right = handoff.plan['bar_assignments']
                handoff.plan.update(policy_version='v2.5',bar_assignments=[
                    dict(first_plan,end_tick=960,ranges=[[0,960]]),
                    dict(first_plan,measure=2,start_tick=960,ranges=[[960,1920]],confirmed_stop=True),dict(right,measure=4)])
                gate.update(timeline_v38=[window(0,960,state='active'),window(960,1920,state='ambient_rest'),
                                          window(1920,7680,state='active')],terminal_start_us=8*US)
                gate['rest_intervals'] = [window(960,1920,clock)]
                if not first_peak:
                    full['peaks'] = [r for r in full['peaks'] if r['time_us']!=2*US]
                _,pure,_ = example.run_plan(data)
                self.assertTrue(pure)
                self.assertEqual(bool(handoff.accepted),first_peak)
                if first_peak:
                    changes = handoff.commit(fixed,[])
                    self.assertEqual(changes[0]['incoming'][0],1920)
                    self.assertEqual(set(changes[0]['removed_note_ids']),{'auto','pair','stray'})


class Protocol(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(self.root),
                                     SMG_YOURMT3_EXPECTED='',SMG_YOURMT3_POLICY='required'))

    def test_default_protocol_and_offline_upgrade_tamper_checks(self):
        old,_ = fixtures.generate(self.root,'3.8',intro=True)
        fresh,_ = fixtures.generate(self.root,'3.9',intro=True)
        p = fresh['arrangements']['guitar']['instrumental_voice_replay']['performance_protocol']
        self.assertEqual((p['version'],p[policy.KEY],p['default_right_hand_policy_version'],p['pure_strum_policy_version']),
                         (6,'3.9','v2.5',4))
        before = json.dumps(old,ensure_ascii=False)
        with ExitStack() as stack:
            for target in ('soundfile.SoundFile','polyphonic_ir_v3.load_ymt3_cache','accompaniment_observations_v38.capture',
                           'accompaniment_plan_v38.measure_vocal','instrumental_arrangement_v2.build_entry_gate'):
                stack.enter_context(patch(target,side_effect=AssertionError(target)))
            upgraded = fixtures.final.rearrange_from_v38_observations(old)
            for project in (old,fresh,upgraded):
                rebuilt, report = fixtures.replay(project)
                self.assertTrue(report['instrumental_arrangement_replayed'])
                g = project['arrangements']['guitar']
                self.assertEqual(json.dumps(rebuilt['arrangements']['guitar']['notes']),json.dumps(g['notes']))
            self.assertEqual(json.dumps(old,ensure_ascii=False),before)
        g = upgraded['arrangements']['guitar']
        replay = g['instrumental_voice_replay']
        obs = replay['instrumental_evidence'][shared.KEY]['observations']
        self.assertEqual(obs,old['instrumental_arrangement_v2']['replay']['evidence'][shared.KEY]['observations'])
        for kind in ('candidate','resolution','terminal','protocol'):
            q = deepcopy(upgraded)
            binding = q['arrangements']['guitar']['instrumental_voice_replay']
            snap = binding['instrumental_evidence'][shared.KEY]
            if kind=='candidate':
                snap['observations']['events'][0]['candidates'][0][3]='organ'
            elif kind=='resolution':
                snap['plan']['resolved_events'].append(dict(id=0,family='organ'))
            elif kind=='terminal':
                snap['plan']['terminal_start_us'] = 0
            else:
                binding['performance_protocol']['version'] = 5
            with self.assertRaises(ValueError,msg=kind):
                fixtures.replay(q)

    def test_unchanged_published_observations_retain_the_bound_byte_layout(self):
        from instrumental_finalization_v2 import rearrange_from_v39_observations
        original,_ = fixtures.generate(self.root,'3.9',intro=True)
        with patch('accompaniment_observations_v38.capture',side_effect=AssertionError('offline')):
            revised = rearrange_from_v39_observations(original)
        self.assertEqual(json.dumps(revised,ensure_ascii=False),json.dumps(original,ensure_ascii=False))

    def test_observation_recompile_rejects_unbound_guitar_fields_before_rebuilding(self):
        from instrumental_finalization_v2 import rearrange_from_v39_observations
        source,_ = fixtures.generate(self.root,'3.9',intro=True)
        for edit in ('lock','configuration','selected','manual_note'):
            with self.subTest(edit=edit):
                edited = deepcopy(source)
                g = edited['arrangements']['guitar']
                if edit=='lock':
                    g['locked_note_ids'] = [g['notes'][0]['id']]
                elif edit=='configuration':
                    g['configuration']['maximum_fret'] += 1
                elif edit=='selected':
                    g['selected_pattern_actions'] = [dict(id='edited')]
                else:
                    g['notes'][0]['manual'] = True
                with patch('instrumental_finalization_v2._rearrange_from_observations') as rebuild:
                    with self.assertRaises(ValueError):
                        rearrange_from_v39_observations(edited)
                    rebuild.assert_not_called()

    def test_piano_transition_list_is_independently_compared_with_the_guitar_report(self):
        from hashlib import sha256
        from piano_v2_source import replay_input_digest
        from piano_v2_stage import unpack, verify_strum_snapshot
        from strum_effective_gate import FIELDS
        fixtures.Replay.check_snapshot(self,'3.9')
        path = self.root/'piano.json.gz'
        original = json.loads(gzip.decompress(path.read_bytes()))
        report = {k:original[k] for k in FIELDS}
        report['strum_groups'] = original['instrumental_arrangement_v2']['strum_groups']
        report['vocal_strum_transitions'] = [dict(section_id='bridge',incoming=[240,480],outgoing=[720,960],
                                                 action_ids=['confirmed'])]
        for changed in ([],[dict(report['vocal_strum_transitions'][0],action_ids=['edited'])]):
            with self.subTest(changed=changed):
                packet = deepcopy(original)
                staged = packet['instrumental_arrangement_v2']
                if changed:
                    staged['vocal_strum_transitions'] = changed
                binding = packet['binding']
                binding['piano_input_digest'] = replay_input_digest(packet['shared_analysis'],packet['harmony_v2'],
                    staged,packet['polyphonic_ir'],packet['sections'],packet['pure_strum_sections'])
                packet['arrangement']['binding'] = binding
                raw = json.dumps(packet['arrangement'],ensure_ascii=False,separators=(',',':')).encode()
                packet['arrangement_sha256'] = sha256(raw).hexdigest()
                path.write_bytes(gzip.compress(json.dumps(packet).encode()))
                with self.assertRaisesRegex(ValueError,'交接与吉他原报告不符'):
                    verify_strum_snapshot(binding,packet,staged['strum_groups'],packet['arrangement']['notes'],report)
                with self.assertRaisesRegex(ValueError,'交接与吉他原报告不符'):
                    unpack(path,original=report)

    def test_piano_snapshot_release_and_protocol_tampering(self):
        from hashlib import sha256
        fixtures.Replay.check_snapshot(self,'3.9')
        from piano_v2_stage import unpack
        path = self.root/'piano.json.gz'
        raw = path.read_bytes()
        with patch('soundfile.SoundFile',side_effect=AssertionError('offline snapshot')):
            source, arranged = unpack(path)
        self.assertEqual(source.binding['performance_protocol'],6)
        self.assertTrue(arranged.validation_report['valid'])
        for field in ('shared_plan_digest','performance_protocol','piano_input_digest'):
            packet = json.loads(gzip.decompress(raw))
            packet['binding'][field] = 'tampered'
            packet['arrangement']['binding'][field] = 'tampered'
            path.write_bytes(gzip.compress(json.dumps(packet).encode()))
            with self.assertRaises(ValueError,msg=field):
                unpack(path)

        for case, message in (('original_gate','有效门控'),('protocol_digest','上游演奏摘要'),
                              ('downgrade','专属字段')):
            with self.subTest(case=case):
                packet = json.loads(gzip.decompress(raw))
                if case=='original_gate':
                    packet['original_gate'] = {}
                elif case=='protocol_digest':
                    packet['binding']['protocol_digest'] = 'bad'
                else:
                    packet['binding'][policy.KEY] = '3.7'
                    packet['instrumental_arrangement_v2'][policy.KEY] = '3.7'
                packet['arrangement']['binding'] = packet['binding']
                arrangement = json.dumps(packet['arrangement'],ensure_ascii=False,separators=(',',':')).encode()
                packet['arrangement_sha256'] = sha256(arrangement).hexdigest()
                path.write_bytes(gzip.compress(json.dumps(packet).encode()))
                with self.assertRaisesRegex(ValueError,message):
                    unpack(path)

    def test_left_to_right_runtime_replays_same_bytes(self):
        p,_ = fixtures.generate(self.root,'3.9',intro=True)
        baseline = fixtures.final._performance_data(p['arrangements']['guitar'])
        def left_to_right(iterable, /, start=0):
            result = start
            for value in iterable:
                result += value
            return result
        with patch('builtins.sum',left_to_right):
            again,_ = fixtures.replay(p)
        self.assertEqual(json.dumps(fixtures.final._performance_data(again['arrangements']['guitar']),sort_keys=True),
                         json.dumps(baseline,sort_keys=True))

    def test_print_timing_revision_reseals_protocol_six_without_media(self):
        from hashlib import sha256
        p,_ = fixtures.generate(self.root,'3.9',intro=True)
        before = deepcopy(p['accepted_vocal_project']['timing'])
        raw = json.dumps(p).encode()
        path = self.root/'project.json'
        path.write_bytes(raw)
        fixtures.rebar(p)
        with (patch('soundfile.SoundFile',side_effect=AssertionError),
              patch('polyphonic_ir_v3.load_ymt3_cache',side_effect=AssertionError),
              patch('accompaniment_observations_v38.capture',side_effect=AssertionError)):
            fixtures.printing.prepare_default_print(p,self.root,path,sha256(raw).hexdigest(),self.root/'route',{},
                                                     before['measure_timeline'],before,True,None)
            fixtures.final.require_project_policy(p,'3.9')
            rebuilt,_ = fixtures.replay(p)
        self.assertEqual(len(rebuilt['accepted_vocal_project']['timing']['measure_timeline']),5)
