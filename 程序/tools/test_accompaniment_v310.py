"""Protocol 7 source evidence, exact picking, engraving and historical replay."""
from collections import defaultdict
from contextlib import ExitStack
from copy import deepcopy
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import xml.etree.ElementTree as ET

from accompaniment_analysis import SongClock
from accompaniment_export import _exact_slices
from accompaniment_observations_v38 import US
import accompaniment_plan_v38 as shared
import accompaniment_plan_v39 as precise
import accompaniment_plan_v310 as plan
import accompaniment_policy as policy
from audit_piano_v2 import _music
import default_guitar_song_plan_v26 as right
from export_timing_revision import NS, draw_tab_rhythm, svg_node
from guitar_readability_acceptance import _modern_tab_rows
from guitar_rhythm_beams import rhythm_symbol
from instrumental_finalization_v2 import (rearrange_from_v310_observations, rearrange_from_v38_observations,
                                          rearrange_from_v39_observations)
import piano_original_v38 as piano
import test_default_guitar_strum_replay as fixtures
from test_accompaniment_v39 import attack, guitar_project, piano_fixture, window
from test_harmony_v2_round3 import fixture


def clock_at(quarter=.5,count=4):
    voice = fixture(count)['accepted_vocal_project']
    voice['timing']['knots'] = [dict(quarter=0,seconds=0),dict(quarter=4*count,seconds=4*count*quarter)]
    voice.update(quantized_notes=[],vocal_cleanup_v38=dict(record=dict(decisions=[])))
    return SongClock(voice)


def backing_role(leader='guitar',style='strum',grid=60,coverage=.61,continuous=True):
    return dict(leader=leader,style=style,picking_grid=grid,start_tick=0,end_tick=1920,
                routes=dict(guitar=dict(mode='synthesis',coverage=coverage),piano=dict(mode='cross_adapt')),
                guitar_backing=dict(continuous_picking=continuous,cluster_count=5))


class PassOne(TestCase):
    def test_pad_exclusion_and_separate_guitar_family_confirmation(self):
        clock = clock_at()
        strings = [attack(clock,i,t,68+i%5,'strings_ensemble') for i,t in enumerate(range(0,1920,120))]
        other = [attack(clock,20+i,t,p) for i,(t,p) in enumerate(zip((0,240,480,720,1200),(40,52,57,64,59)))]
        for family in ('strings_ensemble','synth_pad','organ'):
            with self.subTest(family=family):
                rows = [dict(r,family=family,candidates=[[*c[:3],family,48] for c in r['candidates']]) for r in strings]
                # A single-view guitar alternate cannot use the piano's multi-view admission.
                row = attack(clock,40,1440,50,'piano',rise_db=1)
                row['candidates'].append(['alt',row['start_us'],row['end_us'],'guitar',25])
                packet = plan.build(clock.project,{},dict(events=rows+other+[row]),dict(peaks=[]))
                bar = packet['bars'][0]
                self.assertEqual(bar['leader'],family)
                self.assertEqual(bar['guitar_backing']['attack_count'],len(other))
                self.assertTrue(bar['guitar_backing']['continuous_picking'])
                self.assertTrue(right.picking_v26(bar,dict(strong_drums=False,piano_share=0)))
                self.assertFalse(right.picking_v26(bar,dict(strong_drums=True,piano_share=0)))
                self.assertFalse(right.picking_v26(bar,dict(strong_drums=False,piano_share=.46)))
                self.assertNotIn(40,packet['guitar_attacks'])
                self.assertTrue(bar['routes']['guitar']['independent_lead'])
                self.assertTrue(all('guitar_backing' in half for half in packet['halves']))
                pad_only = plan.build(clock.project,{},dict(events=rows),dict(peaks=[]))['bars'][0]
                self.assertIsNone(pad_only['guitar_backing']['non_pad_coverage'])
                self.assertFalse(right.picking_v26(pad_only))
        keys = [attack(clock,i,r['start_tick'],r['pitch'],'piano') for i,r in enumerate(strings)]
        lead = plan.build(clock.project,{},dict(events=keys+other),dict(peaks=[]))['bars'][0]
        self.assertEqual(lead['leader'],'piano')
        self.assertFalse(right.picking_v26(lead))

    def test_piano_keeps_its_attacks_when_guitar_is_also_an_acoustic_candidate(self):
        project,clock = guitar_project(960)
        clock.project.update(quantized_notes=[],vocal_cleanup_v38=dict(record=dict(decisions=[])))
        keys = [attack(clock,i,t,p,'piano') for i,(t,p) in enumerate(
                ((0,52),(240,55),(480,60),(720,57),(960,52),(1200,55),(1440,60),(1680,57)))]
        for r in keys:
            r['candidates'].extend([v,r['start_us'],r['end_us'],'guitar',25] for v in ('e','f'))
        record = dict(events=keys)
        shared_plan = plan.build(clock.project,project['shared_analysis'],record,dict(peaks=[]))
        b = shared_plan['bars'][0]
        self.assertTrue(shared_plan['guitar_attacks'])
        self.assertEqual((b['leader'],b['routes']['piano']['mode']),('piano','original_mirror'))
        self.assertEqual(b['routes']['guitar']['coverage'],0)
        backing = b['guitar_backing']
        self.assertGreater(backing['piano_weight'],0)
        self.assertEqual((backing['guitar_weight'],backing['attack_count'],backing['cluster_count'],
                          backing['beat_span'],backing['continuous_picking']),(0,0,0,0,False))
        snapshot = project[shared.KEY]
        snapshot.update(version=7,observations=record,plan=shared_plan)
        guitar = project['arrangements']['guitar']
        right.bridge(project,dict(timeline_v38=shared_plan['gate']),{})
        self.assertEqual(guitar['default_pattern_actions'],[])
        self.assertEqual(guitar['default_right_hand_plan']['bar_assignments'],[])
        self.assertFalse(right.picking_v26(dict(b,guitar_backing=dict(continuous_picking=True))))
        self.assertFalse(right.picking_v26(dict(backing_role(),strong_drums=True)))

    def test_occasional_three_note_pinches_do_not_block_the_fine_picking_grid(self):
        clock = clock_at(1.16,1)
        bar = clock.project['timing']['measure_timeline'][0]
        pulses = (0,60,180,300,420,540,660,780,900,1020,1140,1260,1380,1500,1620,1740)
        guitar = [attack(clock,i,t,48) for i,t in enumerate(pulses)]
        guitar.extend(attack(clock,20+i,t,p) for i,(t,p) in enumerate(
                      (t,p) for t in (180,660) for p in (52,55)))
        route = backing_role()
        phrases = plan._picking_phrases([bar],[route],[sorted(guitar,key=lambda r:r['start_tick'])],
                                       [window(0,1920,state='active')],
                                       dict(harmony=[window(0,1920,name='C',pitch_classes=[0,4,7])]),clock,())
        self.assertEqual(phrases,[[0]])
        self.assertEqual(route['picking_grid'],60)
        chords = [attack(clock,i,t,p) for i,(t,p) in enumerate(
                  (t,p) for t in range(0,1920,240) for p in (48,52,55))]
        self.assertTrue(plan._strong_strum(chords,lambda _: [0,4,7],clock))

    def test_disjoint_collision_pairs_and_75ms_boundary(self):
        clock = clock_at(.8)
        bar = clock.project['timing']['measure_timeline'][0]
        rows = [attack(clock,i,t) for i,t in enumerate((8,53,488,533))]
        self.assertEqual(rows[1]['start_us']-rows[0]['start_us'],75_000)
        self.assertEqual(plan.picking_grid(bar,rows,clock),60)
        self.assertEqual(plan.picking_grid(bar,rows[:3],clock),120)
        just_short = [*rows[:3],dict(rows[3],start_us=rows[3]['start_us']-1)]
        self.assertEqual(plan.picking_grid(bar,just_short,clock),120)
        far_from_center = [*rows[:2],attack(clock,2,499),attack(clock,3,554)]
        self.assertEqual(plan.picking_grid(bar,far_from_center,clock),120)

    def test_pinches_42ms_and_slow_pulse_55ms(self):
        clock = clock_at(.9)
        bar = clock.project['timing']['measure_timeline'][0]
        a,b = (attack(clock,i,t) for i,t in enumerate((60,180)))
        pinch = dict(a,id=2,pitch=52,start_us=a['start_us']+42_000)
        self.assertEqual([len(g) for g in plan.onset_clusters([a,pinch,b])],[2,1])
        pinch['start_us'] += 1_000
        self.assertEqual([len(g) for g in plan.onset_clusters([a,pinch,b])],[1,1,1])
        near = [dict(r,id=r['id']+2,start_us=r['start_us']+54_999) for r in (a,b)]
        self.assertEqual(plan.picking_grid(bar,[a,b,*near],clock),120)
        for r in near:
            r['start_us'] += 1
        self.assertEqual(plan.picking_grid(bar,[a,b,*near],clock),60)

    def test_fine_start_moves_only_the_active_edge(self):
        clock = clock_at(.8)
        attacks = [attack(clock,0,52),attack(clock,1,180)]
        windows = shared._timeline(clock,attacks,precise=True,grid=60)
        windows = plan.limit_at_start_v310(windows,attacks,clock)
        gate = dict(timeline_v38=windows)
        self.assertIsNone(plan.onset_slot(gate,clock,round(clock.seconds(10)*US),60,grid=60))
        self.assertEqual(plan.onset_slot(gate,clock,attacks[0]['start_us'],60,grid=60),60)


class LoopSupport(TestCase):
    def setUp(self):
        self.clock = clock_at(.8)
        self.voice = self.clock.project
        self.bars = self.voice['timing']['measure_timeline']
        self.settings = dict(harmony_windows=[window(0,1920,selected=dict(name='C',pitch_classes=[0,4,7]))])
        self.weak = attack(self.clock,90,240,52,views=('a',),rise_db=1.8)

    def rows(self, exact):
        local = []
        for i,b in enumerate(self.bars):
            p = (48,55) if exact else (40+i,57+i)
            notes = [(0,p[0]),(480,p[1]),(960,57+i),(1440,64+i)]
            if i:
                notes.append((240,52 if exact else 67+i))
            local.append([attack(self.clock,10*i+j,b['start_tick']+t,p) for j,(t,p) in enumerate(notes)])
        return local

    def build(self,local,*extra,**settings):
        return plan.build(self.voice,dict(self.settings,**settings),
                          dict(events=[r for b in local for r in b]+list(extra)),dict(peaks=[]))

    def test_exact_and_relative_loop_keep_pass_one_identical(self):
        for exact in (True,False):
            with self.subTest(exact=exact):
                local = self.rows(exact)
                with patch('accompaniment_plan_v39.repeated_support',side_effect=AssertionError('pass one')):
                    before = self.build(local)
                    after = self.build(local,self.weak)
                self.assertNotIn(90,before['repeated_support'])
                self.assertIn(90,after['repeated_support'])
                self.assertNotIn(90,after['guitar_attacks'])
                for key in ('gate','bars','halves','phrases','guitar_attacks','effective_sections'):
                    self.assertEqual(before[key],after[key])
        local = self.rows(False)
        local[3].pop()
        # Add octave and view duplicates in a voting bar. It still contributes one vote.
        support = local[1][-1]
        local[1] += [dict(support,id=81),dict(support,id=82,pitch=support['pitch']-12)]
        self.assertNotIn(90,self.build(local,self.weak)['repeated_support'])

    def test_support_with_different_grid_sizes_uses_the_source_clock(self):
        local = self.rows(True)
        rows = [r for b in local for r in b]+[self.weak]
        routes = [dict(b,picking_grid=g) for b,g in zip(self.bars,(60,120,120,120))]
        active = [window(0,self.clock.total_ticks,state='active')]
        found = list(plan.repeated_support(dict(events=rows),rows,local,self.bars,routes,[],active,
                                           self.voice,self.settings,[],round(self.clock.seconds(self.clock.total_ticks)*US)))
        self.assertEqual([r['id'] for r in found],[90])

    def test_same_pitch_recovery_cannot_duplicate_either_pass(self):
        local = self.rows(True)
        early = attack(self.clock,90,228,52,'piano',rise_db=2)
        late = attack(self.clock,91,240,52,'piano',rise_db=2)
        for row in (early,late):
            row['candidates'].append(['alt',row['start_us'],row['end_us'],'guitar',25])
        self.assertEqual(late['start_us']-early['start_us'],20_000)

        def recover(*alternates):
            rows = sorted([r for b in local for r in b]+list(alternates),key=lambda r:r['start_us'])
            return [r['id'] for r in plan.repeated_support(
                dict(events=rows),rows,local,self.bars,[dict(b,picking_grid=120) for b in self.bars],
                [],[window(0,self.clock.total_ticks,state='active')],self.voice,self.settings,[],9*US)]

        self.assertEqual(recover(late),[91])
        self.assertEqual(recover(early,late),[90])
        local[0].append(attack(self.clock,80,252,52))
        self.assertEqual(recover(early,late),[])

    def test_recovery_requires_local_acoustics_and_no_vocal_or_octave_leak(self):
        local = self.rows(True)
        for edit in (dict(end_us=self.weak['start_us']+44_999),dict(contrast_db=2.99),dict(band_db=-86),
                     dict(band_db=-53),dict(rise_db=1.49)):
            with self.subTest(edit=edit):
                self.assertNotIn(90,self.build(local,dict(self.weak,**edit))['repeated_support'])
        local[0].append(attack(self.clock,80,240,40,band_db=-30))
        self.assertNotIn(90,self.build(local,self.weak)['repeated_support'])
        local[0].pop()
        self.voice['quantized_notes'] = [dict(id=99,start_tick=120,end_tick=360,pitch_midi=64)]
        decisions = self.voice['vocal_cleanup_v38']['record']
        decisions['decisions'] = [dict(id=99,kind='wordless_vocal',strong=True,relative_db=-6,independence_db=12)]
        self.assertNotIn(90,self.build(local,self.weak)['repeated_support'])
        self.assertIn(90,self.build(local,dict(self.weak,rise_db=4))['repeated_support'])
        decisions['decisions'][0]['kind'] = 'removed_leakage'
        self.assertIn(90,self.build(local,self.weak)['repeated_support'])

    def test_closed_pass_one_gate_and_final_ringout_are_not_opened_by_repeat(self):
        local = self.rows(True)
        record = dict(events=[r for b in local for r in b]+[self.weak])
        routes = [dict(b,picking_grid=120) for b in self.bars]
        for state in ('ambient_rest','ringout'):
            windows = [window(0,120,state='active'),window(120,360,state=state),
                       window(360,self.clock.total_ticks,state='active')]
            repeats = list(plan.repeated_support(record,record['events'],local,self.bars,routes,[],
                           windows,self.voice,self.settings,[],9*US))
            self.assertEqual(repeats,[])
        packet = self.build(local,self.weak)
        snapshot = dict(version=7,plan=packet,observations=record)
        section = window(0,1920,self.clock,section_id='intro',kind='intro',section_status='analyzed_active')
        hole = window(220,260,self.clock,section_id='intro')
        raw = dict(allowed_onset_intervals=[section],texture_onset_intervals=[section],ringout_intervals=[hole])
        gate = shared.combine(raw,snapshot,self.clock,dict(sections=[section]))
        self.assertFalse(shared.allowed(gate['timeline_v38'],240))
        self.assertNotIn(90,gate['section_activity_v38']['intro']['attacks'])


class Picking(TestCase):
    def test_dense_fine_bar_omits_weak_repeats_before_primary_attacks(self):
        groups = [dict(tick=i*60,measure=1,picking_grid=60,
                       rows=[dict(id=i,views=['guitar'],rise_db=5,recovered=i>=9)]) for i in range(17)]
        details = {}
        retained = right._fit_picking_density(groups,{1:window(0,1920)},details)
        self.assertEqual(len(retained),16)
        self.assertEqual(retained[:9],groups[:9])
        self.assertEqual(len(details['picking_spacing_omissions']),1)
        self.assertTrue(all(r['reason']=='print_spacing' and r['evidence_refs'][0]>=9
                            for r in details['picking_spacing_omissions']))

    def test_a4_budget_trims_the_lyric_heavy_row_and_keeps_the_pulse(self):
        bars = {i+1:window(i*1920,(i+1)*1920) for i in range(6)}
        groups = [dict(tick=b['start_tick']+t,measure=i,picking_grid=60,
                       rows=[dict(id=b['start_tick']+t,views=['guitar'],rise_db=5,recovered=t%480!=0)])
                  for i,b in bars.items() for t in range(0,1920,120)]
        lyrics = [dict(start_tick=bars[i]['start_tick']+j*240,lyric=dict(text='words'))
                  for i in (1,2,3) for j in range(8)]
        details = {}
        retained = right._fit_picking_density(groups,bars,details,lyrics)
        omissions = details['picking_spacing_omissions']
        self.assertTrue(omissions)
        self.assertTrue(all(row['measure']<=3 and row['start_tick']%480!=0 for row in omissions))
        self.assertEqual([g for g in retained if g['measure']>=4],groups[48:])
        self.assertLessEqual(max(b['tick']-a['tick'] for a,b in zip(retained,retained[1:])),240)
        self.assertEqual(right._fit_picking_density(groups,bars,details,lyrics),retained)

    def test_edit_keeps_a_legal_fine_release(self):
        from guitar_pattern_selection import _natural_release_notation
        from guitar_pattern_performance import notation_notes

        g = dict(notes=[dict(id='kept', start_tick=0, end_tick=180)])
        g['natural_release_notation'] = _natural_release_notation(g['notes'],{'kept'},grid=60)
        self.assertEqual(notation_notes(g)[0]['end_tick'],180)
        g['natural_release_notation'] = _natural_release_notation(g['notes'],{'kept'})
        self.assertEqual(notation_notes(g)[0]['end_tick'],240)

    def test_sweep_priority_and_rejected_sweep_falls_through(self):
        route = backing_role(continuous=False)
        detail = dict(valid=True,strong_drums=False,piano_share=0,ge2=1,ge3=0,r2=.1,r3=0,
                      slots=[0,240],guitar_share=.65,mix_guitar_share=.65,rms=.1,chord_match=.9,onsets=[0,240])
        base = dict(measure=1,start_tick=0,end_tick=1920,ranges=[[0,1920]],pattern_id='OLD',
                    realization_kind='template',guitar_observed=True)
        score = dict(bars=[route],gate=[window(0,1920,state='active')])
        b = dict(base)
        right.smooth_v26([b],{1:detail},score)
        self.assertEqual((b['realization_kind'],b['continuity_reason'],b['picking_grid']),
                         ('source_picking','guitar_picking_fallback',60))
        e = dict(realization_kind=b['realization_kind'],start_tick=0,action_span_ticks=60)
        self.assertEqual(piano._channel(route,[e],protocol=7),'guitar_picking')
        sweep = dict(e,realization_kind='transcribed_strum',start_tick=480,action_span_ticks=120)
        self.assertEqual(piano._channel(route,[e,sweep],protocol=7,tick=500),'guitar_strum')
        self.assertEqual(piano._channel(route,[e,sweep],protocol=7,tick=0),'guitar_picking')
        b = dict(base,nominal_strum=True)
        right.smooth_v26([b],{1:detail},score)
        self.assertEqual((b['realization_kind'],b['picking_grid']),('transcribed_strum',120))
        for edit in (dict(strong_drums=True),dict(cadence=True),dict(piano_share=.46),dict(valid=False)):
            b = dict(base)
            right.smooth_v26([b],{1:dict(detail,**edit)},score)
            self.assertEqual(b['realization_kind'],'template')

    def fine_guitar(self):
        project,clock = guitar_project(960,attacks=[(0,23,40),(1,40,64),(2,66,59),(3,180,55),(4,360,39)])
        snap = project[shared.KEY]
        snap.update(version=7)
        snap['plan'].update(version=4,guitar_attacks=list(range(5)))
        snap['plan']['bars'][0]['picking_grid'] = 60
        for i,end in enumerate((180,185,117,300,480)):
            row = snap['observations']['events'][i]
            row['end_us'] = round(clock.seconds(end)*US)
        g = project['arrangements']['guitar']
        report = g['default_right_hand_plan']
        report.update(policy_version='v2.6',out_of_range_picking_events=[])
        g['default_right_hand_policy_version'] = 'v2.6'
        actions,notes = right._play(project,report,[(0,480)])
        g.update(notes=notes,default_pattern_actions=actions)
        return clock,snap,g

    def test_pinches_unified_release_partial_span_and_range_proof(self):
        clock,snap,g = self.fine_guitar()
        actions = g['default_pattern_actions']
        self.assertEqual([a['start_tick'] for a in actions],[0,60,180])
        self.assertEqual(actions[0]['kind'],'pinch')
        self.assertCountEqual(actions[0]['evidence_refs'],[0,1])
        self.assertEqual(next(n['end_tick'] for n in g['notes'] if n['source_picking_ref']==2),120)
        self.assertEqual(g['default_right_hand_plan']['out_of_range_picking_events'],
                         [dict(id=4,pitch=39,measure=1,capo=0)])
        gate = dict(timeline_v38=snap['plan']['gate'],rest_intervals=[],allowed_onset_intervals=[])
        right.verify_picking(g,snap,gate,clock)
        n = next(n for n in g['notes'] if n['source_picking_ref']==1)
        n['start_tick'] = 60
        with self.assertRaises(ValueError):
            right.verify_picking(g,snap,gate,clock)

    def test_fast_near_pinches_keep_both_source_notes_and_respect_the_recording_gate(self):
        project,clock = guitar_project(960,attacks=[(0,29,52),(1,69,60)])
        snap = project[shared.KEY]
        snap['version'] = 7
        snap['plan'].update(version=4,guitar_attacks=[0,1])
        bar = snap['plan']['bars'][0]
        bar['picking_grid'] = 60
        guitar = project['arrangements']['guitar']
        gate = dict(timeline_v38=snap['plan']['gate'],rest_intervals=[],allowed_onset_intervals=[])
        actions,notes = right._play(project,guitar['default_right_hand_plan'],[(0,480)])
        guitar.update(notes=notes,default_pattern_actions=actions)
        self.assertEqual([(e['start_tick'],e['evidence_refs']) for e in actions],[(0,[0]),(60,[1])])
        right.verify_picking(guitar,snap,gate,clock)
        rows = snap['observations']['events']
        self.assertEqual(right._place(clock,gate,bar,60,rows,(),(),(),())[1],rows)
        self.assertEqual(right._place(clock,gate,bar,60,rows,(),[(61,80)],(),())[1],rows[:1])
        self.assertEqual(right._place(clock,gate,bar,60,rows,(),(),[61],())[1],rows[:1])
        quiet = dict(gate,quiet_us=[(70_000,75_000)])
        self.assertEqual(right._place(clock,quiet,bar,60,rows,(),(),(),())[1],rows[:1])
        played = [dict(e,pitches=[n['pitch_midi'] for n in notes if n['id'] in e['note_ids']])
                  for e in actions]
        source,form = piano_fixture(clock,rows,actions=played,gate=gate)
        source.accompaniment_v38['version'] = 7
        source.accompaniment_v38['plan'] = snap['plan']
        source.binding[policy.KEY] = '3.10'
        keys,decisions = piano.material(source,form)
        self.assertEqual([(n['on_tick'],n['pitch_midi']) for n in keys],[(0,52),(60,60)])
        self.assertTrue(all(piano.verify_source_note(source,n) for n in keys))
        self.assertEqual(_music(source,SimpleNamespace(notes=keys,source_decisions=decisions))['rhythm_errors'],[])

    def test_coarse_grid_keeps_a_pinch_across_the_rounding_midpoint(self):
        project,clock = guitar_project(960,attacks=[(0,51,52),(1,70,60)])
        snap = project[shared.KEY]
        snap['version'] = 7
        snap['plan'].update(version=4,guitar_attacks=[0,1])
        snap['plan']['bars'][0]['picking_grid'] = 120
        guitar = project['arrangements']['guitar']
        actions,notes = right._play(project,guitar['default_right_hand_plan'],[(0,480)])
        guitar.update(notes=notes,default_pattern_actions=actions)
        self.assertEqual([(e['start_tick'],e['kind'],e['evidence_refs']) for e in actions],[(0,'pinch',[0,1])])
        right.verify_picking(guitar,snap,dict(timeline_v38=snap['plan']['gate']),clock)

    def test_coarse_grid_uses_an_inclusive_42_ms_pinch_at_180_bpm(self):
        for gap, expected in ((42_000, [(480,'pinch',[0,1])]),
                              (42_001, [(480,'pluck',[0]),(600,'pluck',[1])])):
            with self.subTest(gap_us=gap):
                project,_ = guitar_project(960)
                clock = clock_at(60/180,count=1)
                project['accepted_vocal_project']['timing']['knots'] = clock.project['timing']['knots']
                snap = project[shared.KEY]
                snap['version'] = 7
                snap['observations']['events'] = [attack(clock,i,clock.tick(us/US),pitch)
                    for i,us,pitch in ((0,363_333,52),(1,363_333+gap,60))]
                snap['plan'].update(version=4,guitar_attacks=[0,1],
                                    terminal_start_us=round(clock.seconds(clock.total_ticks)*US))
                snap['plan']['bars'][0]['picking_grid'] = 120
                guitar = project['arrangements']['guitar']
                actions,notes = right._play(project,guitar['default_right_hand_plan'],[(0,960)])
                guitar.update(notes=notes,default_pattern_actions=actions)
                self.assertEqual([(e['start_tick'],e['kind'],e['evidence_refs']) for e in actions],expected)
                right.verify_picking(guitar,snap,dict(timeline_v38=snap['plan']['gate']),clock)

    def test_ordinary_print_raises_only_action_labels_and_clears_a_measure_number(self):
        from export_timing_revision import render_row
        from platform_runtime import CHROME
        from playwright.sync_api import sync_playwright
        from test_guitar_tab_marks import score_fixture

        project,bars = score_fixture()
        guitar = project['arrangements']['guitar']
        guitar['selected_pattern_actions'] += [
            dict(id='pinch',start_tick=0,action_span_ticks=120,kind='pinch',strings=[5,3,2],
                 note_ids=['held','changed','open']),
            *(dict(id=kind,start_tick=t,action_span_ticks=120,kind=kind,strings=[],note_ids=[])
              for kind,t in (('air',240),('hold',480),('stop',720))),
        ]
        route = dict(actual_measure_timeline=bars,repeat_groups=[],blocks=[
            dict(id='first',canonical_first=1,canonical_last=1,occurrences=[dict(first=1,last=1)])])
        screen = ET.fromstring(render_row(project,bars[:1],True))
        with TemporaryDirectory() as tmp:
            fixtures.printing.draw_saved_route(project,route,Path(tmp))
            printed = ET.parse(Path(tmp)/'guitar/rows/repeat_001.svg').getroot()
        labels = {g.get('data-action-kind'): g.find(NS+'text')
                  for g in screen.iter(NS+'g') if g.get('data-action-kind')}
        self.assertEqual({k: (t.text,t.get('y')) for k,t in labels.items()},
                         {k: (s,'322') for k,s in (('pinch','合'),('air','空'),('hold','延'),('stop','止'))})
        for label in labels.values():
            label.set('y','307')
        body = printed.find(f'{NS}g/{NS}g')
        self.assertEqual([ET.tostring(n) for n in body],
                         [ET.tostring(n) for n in screen if n.tag != NS+'rect'])
        svg_node(printed,'text','18',x=labels['pinch'].get('x'),y=326,
                 font_size=11,text_anchor='middle',data_measure_label='true')
        overlap = '''() => {
            const a = document.querySelector('[data-measure-label]').getBoundingClientRect();
            const b = document.querySelector('g[data-action-kind="pinch"] > text').getBoundingClientRect();
            return a.left < b.right && b.left < a.right && a.top < b.bottom && b.top < a.bottom;
        }'''
        with sync_playwright() as tool:
            browser = tool.chromium.launch(executable_path=CHROME,headless=True)
            page = browser.new_page()
            page.set_content(ET.tostring(printed,encoding='unicode'))
            self.assertFalse(page.evaluate(overlap))
            page.locator('g[data-action-kind="pinch"] > text').evaluate("label => label.setAttribute('y','322')")
            self.assertTrue(page.evaluate(overlap))

    def test_export_and_visible_third_beam_for_adjacent_verified_pick(self):
        _,_,g = self.fine_guitar()
        self.assertEqual(_exact_slices(0,60,1920,grid=60),
                         [dict(start_tick=0,duration_ticks=60,type='32nd',dots=0)])
        self.assertEqual(_exact_slices(0,60,1920)[0]['type'],'16th')
        self.assertEqual(rhythm_symbol(60),(3,0))
        # The first stem ends at the next verified 60-tick picking onset.
        g['default_pattern_actions'][0]['picking_grid'] = 120
        g['default_pattern_actions'][0]['action_span_ticks'] = 120
        root = ET.Element(NS+'svg')
        attacks = defaultdict(list)
        for s in range(1,7):
            svg_node(root,'line',y1=300+18*s,**{'class':'tab-string-line'})
        for n in g['notes']:
            attacks[n['start_tick']].append(n)
            node = svg_node(root,'g',data_string=n['string'],data_fret=n['fret'],
                            data_note_id=n['id'],data_start_tick=n['start_tick'])
            svg_node(node,'text',str(n['fret']),y=306+18*n['string'])
        draw_tab_rhythm(root,g,dict(window(0,1920),meter=[4,4],number=1),attacks,lambda t:30+t, {})
        with TemporaryDirectory() as tmp:
            path = Path(tmp)/'row.svg'
            path.write_bytes(ET.tostring(root))
            self.assertTrue(_modern_tab_rows([path],g)[1]['valid'])
            old = dict(g,default_right_hand_policy_version='v2.5')
            self.assertFalse(_modern_tab_rows([path],old)[1]['valid'])
            beam = next(n for n in root.iter(NS+'line') if n.get('data-beam-level')=='2')
            beam.set('y1','500')
            beam.set('y2','500')
            path.write_bytes(ET.tostring(root))
            self.assertFalse(_modern_tab_rows([path],g)[1]['valid'])

    def test_piano_source_note_and_audit_allow_only_bound_fine_notes(self):
        clock = clock_at(.9,1)
        rows = [attack(clock,i,t,p) for i,(t,p) in enumerate(((0,52),(60,55),(120,59)))]
        actions = [dict(id=f'pick{i}',start_tick=r['start_tick'],action_span_ticks=60,pitches=[r['pitch']],
                        evidence_refs=[i],pattern_id='SOURCE_PICKING',realization_kind='source_picking',picking_grid=60)
                   for i,r in enumerate(rows)]
        source,form = piano_fixture(clock,rows,actions=actions)
        source.binding[policy.KEY] = '3.10'
        source.accompaniment_v38['version'] = 7
        source.accompaniment_v38['plan'].update(guitar_attacks=list(range(3)),version=4)
        source.accompaniment_v38['plan']['bars'][0]['picking_grid'] = 60
        notes,decisions = piano.material(source,form)
        self.assertEqual([(n['on_tick'],n['written_end_tick']) for n in notes],[(0,60),(60,120),(120,180)])
        for i,n in enumerate(notes):
            n['id'] = f'n{i}'
            self.assertTrue(piano.verify_source_note(source,n))
        package = SimpleNamespace(notes=notes,source_decisions=decisions)
        self.assertEqual(_music(source,package)['rhythm_errors'],[])
        source.binding[policy.KEY] = '3.9'
        self.assertEqual(_music(source,package)['rhythm_errors'],['n0','n1','n2'])

    def test_piano_action_grid_overrides_the_bar_with_a_shared_fallback(self):
        for bar_grid,action_grid in ((60,120),(120,60),(120,None),(60,None)):
            with self.subTest(bar_grid=bar_grid,action_grid=action_grid):
                grid = action_grid or bar_grid
                clock = clock_at(.9,1)
                row = attack(clock,0,grid,60)
                action = dict(id='pick',start_tick=grid,action_span_ticks=60,pitches=[60],evidence_refs=[0],
                              pattern_id='SOURCE_PICKING',realization_kind='source_picking')
                if action_grid:
                    action['picking_grid'] = action_grid
                source,form = piano_fixture(clock,[row],actions=[action])
                source.binding[policy.KEY] = '3.10'
                source.accompaniment_v38['version'] = 7
                source.accompaniment_v38['plan'].update(guitar_attacks=[0],version=4)
                source.accompaniment_v38['plan']['bars'][0]['picking_grid'] = bar_grid
                notes,decisions = piano.material(source,form)
                n, = notes
                self.assertEqual((n['on_tick'],n['written_end_tick']),(grid,2*grid))
                self.assertEqual(piano.source_note_grid(source,n),grid)
                self.assertTrue(piano.verify_source_note(source,n))
                errors = _music(source,SimpleNamespace(notes=notes,source_decisions=decisions))
                self.assertEqual((errors['rhythm_errors'],errors['tone_errors']),([],[]))

    def test_piano_cannot_restore_a_guitar_onset_omitted_for_print_spacing(self):
        clock = clock_at(.9,1)
        rows = [attack(clock,i,t,p) for i,(t,p) in enumerate(((0,52),(180,55)))]
        action = dict(id='pick',start_tick=0,action_span_ticks=60,pitches=[52],evidence_refs=[0],
                      pattern_id='SOURCE_PICKING',realization_kind='source_picking',picking_grid=60)
        source,form = piano_fixture(clock,rows,actions=[action])
        source.binding[policy.KEY] = '3.10'
        source.accompaniment_v38['version'] = 7
        source.accompaniment_v38['plan'].update(guitar_attacks=[0,1],version=4)
        source.accompaniment_v38['plan']['bars'][0]['picking_grid'] = 60
        all_notes,_ = piano.material(source,deepcopy(form))
        omitted = next(n for n in all_notes if n['source_id']=='observation/1')
        self.assertTrue(piano.verify_source_note(source,omitted))
        source.binding['protocol_material'] = dict(metadata=dict(picking_spacing_omitted_refs=[1]))
        notes,_ = piano.material(source,form)
        self.assertEqual([n['source_id'] for n in notes],['action/pick'])
        self.assertFalse(piano.verify_source_note(source,omitted))


class Protocol(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(self.root),
                                     SMG_YOURMT3_EXPECTED='',SMG_YOURMT3_POLICY='required'))

    def test_explicit_replay_of_all_three_legacy_shared_protocols(self):
        projects = [fixtures.generate(self.root,version,intro=True)[0] for version in ('3.8','3.9','3.10')]
        self.assertEqual([policy.shared_plan_version_for(p) for p in (5,6,7)],[2,3,4])
        with ExitStack() as stack:
            for name in ('soundfile.SoundFile','polyphonic_ir_v3.load_ymt3_cache','accompaniment_observations_v38.capture',
                         'accompaniment_plan_v38.measure_vocal','instrumental_arrangement_v2.build_entry_gate'):
                stack.enter_context(patch(name,side_effect=AssertionError(name)))
            legacy = rearrange_from_v38_observations(projects[0])
            self.assertEqual(legacy['instrumental_arrangement_v2'][policy.KEY],'3.9')
            self.assertEqual(json.dumps(rearrange_from_v39_observations(projects[1])),
                             json.dumps(projects[1]))
            for expected,p in zip((5,6,7),projects):
                g = p['arrangements']['guitar']
                binding = g['instrumental_voice_replay']
                snap = binding['instrumental_evidence'][shared.KEY]
                protocol = binding['performance_protocol']
                self.assertEqual((protocol['version'],snap['version'],snap['plan']['version']),
                                 (expected,expected,policy.shared_plan_version_for(expected)))
                self.assertEqual(g['default_right_hand_plan']['version'],2)
                original = json.dumps(p)
                replayed,proof = fixtures.replay(p)
                self.assertTrue(proof['instrumental_arrangement_replayed'])
                self.assertEqual(json.dumps(fixtures.final._performance_data(replayed['arrangements']['guitar'])),
                                 json.dumps(protocol['fields']))
                result = rearrange_from_v310_observations(p)
                self.assertEqual(result['instrumental_arrangement_v2'][policy.KEY],'3.10')
                evidence = result['instrumental_arrangement_v2']['replay']['evidence']
                self.assertEqual(json.dumps(evidence[shared.KEY]['observations']),json.dumps(snap['observations']))
                self.assertEqual(json.dumps(p),original)
                if expected==7:
                    self.assertEqual(json.dumps(result),original)

    def test_desktop_resume_keeps_the_transcription_voice_through_guitar_finalization(self):
        import worker

        finish = fixtures.final.finish_generated_guitar
        for version, voice in ((None,'3.2'),('3.10','3.3')):
            with self.subTest(version=version):
                attempt = self.root/(version or 'legacy')
                attempt.mkdir()

                def finish_candidate(project, source_dir, analysis_dir, **_):
                    project['shared_analysis']['automatic_draft_request'] = dict(version=1,status='needs_review')
                    reports = attempt/'reports'
                    demucs = reports/'demucs.json'
                    stems = project['shared_analysis']['input_binding']['sources']
                    worker.write(demucs,dict(checks=dict(demucs_short_inference=dict(
                        outputs={name:stems[name]['path'] for name in ('other','accompaniment')}))))
                    op = SimpleNamespace(request=dict(action='resume',accompaniment_policy_version=version))
                    with patch('platform_runtime.yourmt3_paths',return_value=(attempt/'python.exe',
                               attempt/'model.ckpt',attempt)):
                        report = worker.prepare_transcription(op,demucs,reports)
                    self.assertTrue(report['cache_hit'])
                    self.assertEqual((report.get(policy.KEY),report['voice_policy_version']),(version,voice))
                    env = worker.environment() | op.transcription_env
                    self.assertNotIn('SMG_VOICE_POLICY_VERSION',env)
                    with patch.dict(os.environ,env,clear=True):
                        finish(project,attempt/'score',analysis_dir)
                    candidate = attempt/'score'/'project.json'
                    worker.write(candidate,project)
                    worker.check_accompaniment_policy(op,candidate)
                    worker.verify_transcription(candidate,report,reports)
                    self.assertEqual(report['actual_backend'],'polyphonic_v3_ymt3')
                    self.assertEqual(project['instrumental_arrangement_v2'].get(policy.KEY),version)

                with (patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(attempt),SMG_VOICE_POLICY_VERSION='3.3'),
                      patch.object(fixtures.final,'finish_generated_guitar',side_effect=finish_candidate) as entry):
                    fixtures.generate(attempt,version,intro=True)
                    entry.assert_called_once()

    def test_active_transcription_report_overrides_both_policy_environment_variables(self):
        report_path = self.root/'reports/polyphonic_transcription_report.json'
        report_path.parent.mkdir()
        project = dict(arrangements=dict(guitar=dict(notes=[])),
                       shared_analysis=dict(automatic_draft_request=dict(version=1)))
        for report in (dict(voice_policy_version='3.2'),
                       dict(accompaniment_policy_version='3.9',voice_policy_version='3.3')):
            with (self.subTest(report=report),
                  patch.dict(os.environ,SMG_VOICE_POLICY_VERSION='3.3',SMG_ACCOMPANIMENT_POLICY_VERSION='3.10'),
                  patch.object(fixtures.final,'prepare_default_instrumentals') as prepare,
                  patch.object(fixtures.final,'require_project_policy')):
                report_path.write_text(json.dumps(report),'utf8')
                fixtures.final.finish_generated_guitar(project,self.root/'score',self.root)
                self.assertEqual((prepare.call_args.kwargs[policy.KEY],prepare.call_args.kwargs['voice_policy_version']),
                                 (report.get(policy.KEY),report['voice_policy_version']))

    def test_direct_finalization_honors_the_legacy_voice_environment(self):
        for voice,expected in (('3.2',None),('3.3','3.12')):
            with (self.subTest(voice=voice),
                  patch.dict(os.environ,SMG_VOICE_POLICY_VERSION=voice),
                  patch.object(fixtures.final,'prepare_default_instrumentals') as prepare,
                  patch.object(fixtures.final,'require_project_policy')):
                os.environ.pop('SMG_ACCOMPANIMENT_POLICY_VERSION',None)
                project = dict(arrangements=dict(guitar=dict(notes=[])))
                fixtures.final.finish_generated_guitar(project,self.root,self.root)
                self.assertEqual((prepare.call_args.kwargs[policy.KEY],prepare.call_args.kwargs['voice_policy_version']),
                                 (expected,voice))

    def test_snapshot_tamper_and_missing_upgrade_field(self):
        p,_ = fixtures.generate(self.root,'3.10',intro=True)
        for key in ('picking_grid','guitar_backing','observations'):
            with self.subTest(key=key):
                q = deepcopy(p)
                snap = q['arrangements']['guitar']['instrumental_voice_replay']['instrumental_evidence'][shared.KEY]
                if key=='observations':
                    del snap['observations']['events'][0]['candidates']
                    with self.assertRaisesRegex(ValueError,'candidates'):
                        rearrange_from_v310_observations(q)
                else:
                    del snap['plan']['bars'][0][key]
                    with self.assertRaises(ValueError):
                        fixtures.replay(q)

    def test_piano_snapshot_rejects_protocol_six_material(self):
        fixtures.Replay.check_snapshot(self,'3.10')
        from piano_v2_stage import unpack

        path = self.root/'piano.json.gz'
        packet = json.loads(gzip.decompress(path.read_bytes()))
        packet['binding']['protocol_material']['version'] = 6
        packet['arrangement']['binding'] = packet['binding']
        encoded = json.dumps(packet['arrangement'],ensure_ascii=False,separators=(',',':')).encode()
        packet['arrangement_sha256'] = sha256(encoded).hexdigest()
        path.write_bytes(gzip.compress(json.dumps(packet).encode()))
        with self.assertRaisesRegex(ValueError,'协议 7'):
            unpack(path)


class PublishedRegression(TestCase):
    def test_read_only_recordings(self):
        from guitar_finger_continuity import validate_finger_continuity
        from piano_v2_source import ROOT

        baseline = ROOT/'maintained/v39_57/rework_2/baseline.json'
        if not baseline.is_file():
            self.skipTest('本机没有四首回传工程的路径清单')
        found = 0
        measures = {'Praise':(3,7,11,12,21),'火烧云':(61,67,68),'一天':(43,47),'童谣1987':(83,)}
        for entry in json.loads(baseline.read_bytes())['published']:
            path = ROOT/entry['project']
            if not path.is_file():
                continue
            raw = path.read_bytes()
            saved = json.loads(raw)
            binding = saved['arrangements']['guitar'].get('instrumental_voice_replay', {})
            version = binding.get('instrumental_evidence', {}).get(policy.KEY)
            if version not in ('3.8', '3.9', '3.10'):
                continue
            found += 1
            title = entry['song']
            key = next(k for k in measures if k in title)
            with self.subTest(song=title):
                with ExitStack() as stack:
                    for name in ('soundfile.SoundFile','polyphonic_ir_v3.load_ymt3_cache',
                                 'accompaniment_observations_v38.capture','instrumental_arrangement_v2.build_entry_gate'):
                        stack.enter_context(patch(name,side_effect=AssertionError(name)))
                    result = rearrange_from_v310_observations(saved)
                guitar = result['arrangements']['guitar']
                self.assertTrue(validate_finger_continuity(guitar,result['accepted_vocal_project'])['valid'])
                snapshot = result['instrumental_arrangement_v2']['replay']['evidence'][shared.KEY]
                clock = SongClock(result['accepted_vocal_project'])
                candidates = {r['id']:r['pitch'] for r in plan.accepted_guitar(snapshot,clock)}
                notes = {n['id']:n for n in guitar['notes']}
                for i in measures[key]:
                    bar = snapshot['plan']['bars'][i-1]
                    actions = [e for e in guitar['default_pattern_actions']
                               if bar['start_tick']<=e['start_tick']<bar['end_tick']]
                    if key=='Praise':
                        picked = [e for e in actions if e.get('realization_kind')=='source_picking']
                        self.assertTrue(picked,i)
                        for e in picked:
                            for ident,ref in zip(e['note_ids'],e['evidence_refs'],strict=True):
                                self.assertEqual(notes[ident]['pitch_midi'],candidates[ref])
                        if i==12:
                            row = next(b for b in guitar['default_right_hand_plan']['bar_assignments'] if b['measure']==i)
                            self.assertEqual(row['ranges'],[[19680,20640]])
                            self.assertTrue(all(19680<=e['start_tick']<20640 for e in picked))
                        if i==21:
                            self.assertEqual(picked[0]['start_tick'],37080)
                            self.assertIn(2284,picked[0]['evidence_refs'])
                    else:
                        self.assertTrue(actions,i)
                        self.assertTrue(all(e.get('realization_kind')=='transcribed_strum' for e in actions),i)
                self.assertEqual(path.read_bytes(),raw)
        if not found:
            self.skipTest('本机没有可用于协议 7 重编的 3.8–3.10 回传工程归档')
