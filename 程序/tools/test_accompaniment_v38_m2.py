"""3.8 里程碑 2。独立核对物理按键、结构、原奏来源和跨乐器乐句。"""
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import gzip
import json
import os

from accompaniment_analysis import SongClock
from accompaniment_observations_v38 import sealed
import accompaniment_plan_v38 as shared
from audit_piano_v2 import gate_errors
import default_guitar_song_plan_v24 as guitar
from harmony_v2_guitar import _digest
import piano_original_v38 as piano
from piano_v2_arrange import arrange_piano_v2,build_candidates
from piano_v2_fingering import solve_fingering
from piano_v2_form import _groups,plan_form
from piano_v2_notation import plan as notation
from piano_v2_patterns import realize_bar,load_patterns
from piano_v2_validate import validate_playability
import test_accompaniment_v38_m1 as m1
from test_harmony_v2_round3 import fixture
import test_default_guitar_strum_replay as fixtures


def observed(i,t,p,family='piano',duration=240,**extra):
    return m1.event(i,t,p,family=family,end_tick=t+duration,end_us=round((t+duration)*1e6/960),**extra)


def score(events=(),count=4,leader='piano',mode='original_mirror',style='other',sections=(),vocal=None):
    v = vocal or fixture(count)['accepted_vocal_project']
    v['notation']['key'].update(tonic='C',fifths=0)
    clock = SongClock(v)
    bars = v['timing']['measure_timeline']
    chords = [dict(chord_id='c'+str(b['number']),measure=b['number'],sounding_name='C',
                   root_pc=0,quality='',bass_pc=0,start_tick=b['start_tick'],end_tick=b['end_tick']) for b in bars]
    harmony = dict(measures=[dict(events=[c]) for c in chords])
    windows = [dict(start_tick=b['start_tick'],end_tick=b['end_tick'],accompaniment_rms=.08,
                    harmonic_rms=.07,drum_ratio=.12,drum_rms=.02) for b in bars]
    gate = dict(timeline_v38=[dict(start_tick=0,end_tick=clock.total_ticks,state='active')],
                allowed_onset_intervals=list(sections),texture_onset_intervals=list(sections),
                rest_intervals=[],ringout_intervals=[],lead_opened_intervals=[])
    roles = [dict(b,leader=leader,style=style,measure=b['number'],routes=dict(piano=dict(mode=mode),
                  guitar=dict(mode='original_mirror'))) for b in bars]
    plan = sealed(bars=roles,gate=gate['timeline_v38'],repeated_support=[],attacks=[r['id'] for r in events],tail_attacks=[],foreground_phrases=[],voice=[])
    packet = dict(plan=plan,observations=dict(events=events))
    ir = dict(sections=list(sections),lead_voice=[],inner_voices=[],motif_voices=[],voice_policy_version='3.3')
    arr = dict(replay=dict(evidence=dict(melody=dict(notes=[]),accompaniment_v38=packet)),
               strum_groups=[],pre_classification_leads=[])
    from piano_v2_stage import action_rows
    binding = dict(accompaniment_policy_version='3.8',effective_gate_digest=_digest(gate),
                   gate_adjustments_digest=_digest([]),strum_actions_digest=_digest(action_rows([])))
    arr.update(original_gate=gate,effective_gate=gate,effective_gate_digest=_digest(gate),
               gate_adjustments=[],gate_adjustments_digest=_digest([]))
    return SimpleNamespace(song='probe',binding=binding,clock=clock,accepted_vocal_project=v,
            shared_analysis=dict(harmony_windows=windows,sections=list(sections)),
            score_end_tick=clock.total_ticks,actual_measure_timeline=bars,gate=gate,sections=ir['sections'],
            polyphonic_ir=ir,pure_strum_sections=[],instrumental_arrangement_v2=arr,chords=chords,
            accompaniment_v38=packet,guitar_actions_v38=[],harmony_v2=harmony)


def key(t,p,hand='right',**extra):
    return dict(dict(id=f'{t}_{p}',measure=1,pitch_midi=p,hand=hand,on_tick=t,voice_role='original',
                     velocity=65,written_end_tick=t+120,key_up_tick=t+120),**extra)


class PianoOriginal(TestCase):
    def check_physics(self,s,a):
        report = validate_playability(a.notes,s.clock,pedal=a.pedal,profile='standard_easy',gate=s.gate,
                                      chords=s.chords,actual_measure_timeline=s.actual_measure_timeline)
        self.assertTrue(report['valid'],report['errors'][:2])
        self.assertFalse(gate_errors(s,report['sounding_spans']))
        self.assertEqual(len(notation(s,a)),len(s.actual_measure_timeline))

    def test_real_two_hands_color_tones_and_order(self):
        inputs = [(0,43),(0,63),(0,67),(240,70),(480,75),(720,73),(960,48),(960,65)]
        s=score([observed(i,t,p) for i,(t,p) in enumerate(inputs)])
        a=arrange_piano_v2(s)
        self.assertEqual(sorted((n['on_tick'],n['pitch_midi']) for n in a.notes),sorted(inputs))
        self.assertEqual({n['hand'] for n in a.notes},{'left','right'})
        self.assertTrue(all(n['origin']=='piano_original' and not n.get('pattern_id') for n in a.notes))
        self.assertEqual([b['pattern_id'] for b in a.form_plan['bar_assignments']],['PIANO_ORIGINAL']*4)
        self.check_physics(s,a)

    def test_sustain_not_an_attack_and_rebound(self):
        events=[observed(0,0,75,duration=600),observed(1,360,75,duration=600,rise_db=.5,band_db=-45),
                observed(2,720,75,duration=360,rise_db=8),observed(3,1080,73)]
        s=score(events)
        a=arrange_piano_v2(s)
        self.assertEqual([n['on_tick'] for n in a.notes],[0,720,1080])
        self.assertEqual(a.notes[0]['source_refs'],[0,1])
        self.assertEqual(a.notes[0]['written_end_tick'],720)
        self.assertTrue(s.clock.seconds(720)-s.clock.seconds(a.notes[0]['key_up_tick'])>=.04)
        self.assertEqual({n['hand'] for n in a.notes},{'right'})
        self.check_physics(s,a)

    def test_no_template_bass_in_both_modes(self):
        for mode in ('original_mirror','original_plus_lead'):
            s=score([observed(0,480,75),observed(1,960,73)],mode=mode)
            a=arrange_piano_v2(s)
            self.assertEqual([(n['hand'],n['pitch_midi']) for n in a.notes],[('right',75),('right',73)])
            self.assertEqual(len(a.form_plan[piano.KEY]['original']),2)

    def test_original_plus_lead_preserves_independent_color(self):
        events=[observed(0,0,48),observed(1,0,64),observed(2,480,78,'wind_brass',720)]
        s=score(events,mode='original_plus_lead')
        s.accompaniment_v38['plan']['bars'][0]['routes']['piano']['independent_lead']=[2]
        a=arrange_piano_v2(s)
        self.assertEqual([(n['pitch_midi'],n['on_tick']) for n in a.notes],[(48,0),(64,0),(78,480)])
        self.assertEqual(a.notes[-1]['origin'],'independent_lead')
        self.check_physics(s,a)

    def test_same_slot_independent_lead_octaves_both_directions(self):
        for first,second in ((75,63),(63,75),(63,63),(60,84),(84,60),(60,79)):
            with self.subTest(original=first,lead=second):
                s=score([observed(1,240,first),observed(2,240,second,'wind_brass')],
                        mode='original_plus_lead')
                s.accompaniment_v38['plan']['bars'][0]['routes']['piano']['independent_lead']=[2]
                a=arrange_piano_v2(s)
                self.assertEqual([(n['pitch_midi'],n['origin']) for n in a.notes],[(first,'piano_original')])
                self.assertTrue(any(n.get('reason')=='lead_overlap' and n['owner']==1 for n in a.source_decisions))
                self.check_physics(s,a)

    def test_two_primary_octaves_first_level_records_source(self):
        for a,b in ((63,75),(60,84),(65,77)):
            rows=[key(240,a,origin='independent_lead',source_id='other',protected_melody=True),
                  key(240,b,origin='piano_original',source_id='piano',protected_melody=True)]
            result,log=piano.allocate(rows,score().clock)
            self.assertEqual([(n['hand'],n['pitch_midi']) for n in result],[('right',b)])
            self.assertEqual([r['step'] for r in log],[1])
            self.assertEqual([n['source'] for n in log[0]['before']],['other','piano'])
            self.assertEqual([n['source'] for n in log[0]['after']],['piano'])

    def test_two_distinct_primary_notes_share_hands(self):
        s=score([observed(1,480,75),observed(2,480,61,'wind_brass')],mode='original_plus_lead')
        s.accompaniment_v38['plan']['bars'][0]['routes']['piano']['independent_lead']=[2]
        a=arrange_piano_v2(s)
        self.assertEqual([(n['hand'],n['pitch_midi']) for n in a.notes],[('left',61),('right',75)])
        self.assertEqual([r['step'] for r in a.fallback_log],[2])
        self.assertTrue(all(piano._primary(n) for n in a.notes))
        self.check_physics(s,a)

    def test_primary_priority_merge_and_overfull_reduction(self):
        bottom=key(0,63,origin='foreground',protected_melody=True)
        top=key(0,75,origin='piano_original',melody_accent=True)
        self.assertEqual(piano._octaves([bottom,top]),[bottom])
        self.assertEqual(piano._octaves([dict(bottom,origin='piano_original'),top]),[top])
        merged=list(piano._variants([bottom,top],3))
        self.assertTrue(any(len(v)==1 and v[0]['id']==bottom['id'] for v in merged))
        self.assertTrue(all(len({n['pitch_midi'] for n in v})==len(v) for v in merged))
        for tag in ('foreground','accent'):
            rows=[key(0,p,protected_melody=True,melody_accent=p==(88 if tag=='foreground' else 70),
                      origin='foreground' if tag=='foreground' and p==70 else 'independent_lead')
                  for p in (55,70,88,99,105)]
            kept,log=piano.allocate(rows,score().clock)
            self.assertEqual(log[-1]['step'],4)
            self.assertEqual([(n['pitch_midi'],n['hand']) for n in kept],[(70,'right')])
            self.assertEqual(log[-1]['after'][0]['id'],rows[1]['id'])

    def test_rapid_primary_jump_still_checks_physics(self):
        s=score()
        for prior,high in ((60,108),(24,51),(105,78)):
            rows=[key(t,p,protected_melody=True,origin='piano_original')
                  for t,p in ((0,prior),(120,high-16),(120,high))]
            notes,log=piano.allocate(rows,s.clock)
            self.assertTrue(any(n['id']==rows[-1]['id'] and (n['pitch_midi']-high)%12==0 for n in notes))
            self.assertTrue(all(r['step']<=4 for r in log))
            piano._release(notes,s.clock)
            self.assertTrue(validate_playability(solve_fingering(notes,s.clock),s.clock)['valid'])

    def test_real_bass_support_without_template(self):
        s = score([observed(1,0,40,'bass'),observed(2,240,73),observed(3,720,75)])
        a = arrange_piano_v2(s)
        self.assertEqual([n['pitch_midi'] for n in a.notes if n['hand']=='left'],[40])
        self.assertEqual([n['on_tick'] for n in a.notes if n['hand']=='right'],[240,720])
        self.check_physics(s,a)

    def test_gate_silence_and_ringout(self):
        s=score([observed(i,t,65+i) for i,t in enumerate((0,480,960,1440))])
        s.gate['timeline_v38']=[dict(start_tick=0,end_tick=480,state='ambient_rest'),
            dict(start_tick=480,end_tick=960,state='active'),dict(start_tick=960,end_tick=1440,state='ringout'),
            dict(start_tick=1440,end_tick=7680,state='active')]
        a=arrange_piano_v2(s)
        self.assertEqual([n['on_tick'] for n in a.notes],[480,1440])

    def test_quiet_repetition_does_not_bridge_rest(self):
        v=m1.original()
        clock=SongClock(v)
        timeline=[dict(start_tick=0,end_tick=480,state='active'),
                  dict(start_tick=480,end_tick=1440,state='ambient_rest'),
                  dict(start_tick=1440,end_tick=7680,state='active')]
        rows=[observed(0,0,72),observed(1,1440,72,rise_db=1.8)]
        touches,_=piano.extract_keys(rows,clock,v['timing']['measure_timeline'],timeline,{0,1})
        self.assertEqual([r['tick'] for r in touches],[0,1440])
        self.assertLessEqual(touches[0]['end'],480)

    def test_five_reduction_levels_and_key_limits(self):
        examples = [
            [key(0,60),key(0,60,id='duplicate',velocity=48)],
            [key(0,p) for p in (50,53,56,59,62)],
            [key(0,45,'left'),key(0,60),key(0,73,protected_melody=True)],
            [key(0,p) for p in range(54,63)],
            [key(0,21,'left'),key(0,40),key(120,106,velocity=44)]]
        for level,rows in enumerate(examples,1):
            clock=score().clock
            result,log=piano.allocate(rows,clock)
            self.assertIn(level,{r['step'] for r in log})
            self.assertTrue(all(r['before'] and 'after' in r and r['problem']['code'] for r in log))
            self.assertTrue(validate_playability(solve_fingering(result,clock),clock)['valid'])
            if level==3:
                self.assertIn(73,[n['pitch_midi'] for n in result])

    def test_dense_words_do_not_thin_original(self):
        notes=[m1.note(i,i*120,120,confidence=.95,pitch_midi=82) for i in range(12)]
        vocal=m1.original(*notes)
        for e in vocal['events']:
            if e['pitch_midi'] is not None:
                e.update(role='main',lyric_index=0)
        events=[observed(i,t,p) for i,(t,p) in enumerate([(0,60),(240,65),(480,69),(720,72),(960,75),(1200,73)])]
        s=score(events,vocal=vocal)
        a=arrange_piano_v2(s)
        self.assertTrue(a.form_plan['bar_assignments'][0]['thin'])
        self.assertEqual([n['on_tick'] for n in a.notes],[0,240,480,720,960,1200])

    def test_cross_adapt_continues_picking_through_short_breath(self):
        notes=[observed(i,i*240,(48,62,67,62)[i%4],'guitar') for i in range(32)]
        section=dict(section_id='gap',kind='interlude',start_tick=1920,end_tick=3840,
                     start_seconds=2.,end_seconds=4.,section_status='analyzed_active')
        s=score(notes,leader='guitar',mode='cross_adapt',style='picking',sections=[section])
        a=arrange_piano_v2(s)
        self.assertEqual([len({n['on_tick'] for n in a.notes if n['measure']==i}) for i in range(1,5)],[8]*4)
        self.assertTrue(all(n['origin']=='guitar_picking' for n in a.notes))
        self.check_physics(s,a)

    def test_half_bar_performance_does_not_mask_sung_half(self):
        gap=dict(section_id='gap',kind='interlude',start_tick=0,end_tick=960,
                 start_seconds=0.,end_seconds=1.,section_status='analyzed_active')
        s=score([observed(1,1200,63,'guitar'),observed(2,1440,67,'guitar')],
                leader='guitar',mode='cross_adapt',style='picking',sections=[gap])
        s.guitar_actions_v38=[dict(id='live',realization_kind='source_picking',start_tick=720,
                                     action_span_ticks=600,pitches=[60],velocities=[68])]
        a=arrange_piano_v2(s)
        self.assertEqual([(n['on_tick'],n['pitch_midi']) for n in a.notes],[(720,60),(1200,63),(1440,67)])
        self.check_physics(s,a)

    def test_vocal_strum_pulses_and_tail(self):
        s=score([],leader='guitar',mode='cross_adapt',style='strum')
        s.guitar_actions_v38=[dict(realization_kind='transcribed_strum',id=str(t),start_tick=t,
                action_span_ticks=120,pitches=[48,55,60,64],velocities=[63,67] if t%480 else [82,78],
                strong=not t%480) for t in range(0,1920,120)]
        s.accompaniment_v38['plan']['tail_attacks']=[dict(start_tick=7200,pitches=[45],ref=[4,0])]
        a=arrange_piano_v2(s)
        right=[n for n in a.notes if n['hand']=='right' and n['measure']==1]
        self.assertTrue(6<=len({n['on_tick'] for n in right})<=10)
        self.assertGreater(max(n['velocity'] for n in right if not n['on_tick']%480),
                           max(n['velocity'] for n in right if n['on_tick']%480))
        self.assertTrue(any(n['hand']=='right' and n['on_tick']==7200 for n in a.notes))
        self.check_physics(s,a)

class Structure(TestCase):
    def test_long_interlude_and_short_breath(self):
        for length in (1,2,3,5):
            section=dict(start_tick=1920,end_tick=1920*(length+1),kind='interlude')
            s=score([],count=length+3,sections=[section])
            plan=plan_form(s)
            after=plan['bar_assignments'][length+1]
            self.assertEqual(after['reset_before'],'long_interlude' if length>=3 else None)
            self.assertEqual(after['section_id']==plan['bar_assignments'][0]['section_id'],length<3)

    def test_rest_reentry_and_sustained_drop_reset_dp(self):
        for reason in ('stop','energy_drop','texture_change'):
            s=score([],count=5)
            if reason=='stop':
                s.gate['timeline_v38']=[dict(start_tick=0,end_tick=1920,state='active'),
                    dict(start_tick=1920,end_tick=2400,state='ringout'),
                    dict(start_tick=2400,end_tick=3840,state='ambient_rest'),
                    dict(start_tick=3840,end_tick=9600,state='active')]
            if reason=='energy_drop':
                for w in s.shared_analysis['harmony_windows'][:2]:
                    w.update(accompaniment_rms=.24,drum_rms=.19,drum_ratio=.65)
            if reason=='texture_change':
                for b in s.accompaniment_v38['plan']['bars'][2:]:
                    b.update(leader='guitar',style='picking')
            plan=plan_form(s)
            self.assertEqual(plan['bar_assignments'][2]['reset_before'],reason)
            self.assertEqual([r['part'] for r in plan['sections']],[0,1])
            self.assertEqual(plan['macro_switches'],0)
            if reason=='energy_drop':
                self.assertNotEqual(plan['sections'][0]['main_pattern'],plan['sections'][1]['main_pattern'])

    def test_density_reduces_chord_size_before_attack_count(self):
        s=score([],leader='other',mode='synthesis')
        s.accepted_vocal_project['events']=[dict(id=str(t),start_tick=t,duration_ticks=240,pitch_midi=64,
                    role='main',lyric_index=0,grace=False,ties=[]) for t in range(0,1920,240)]
        plan=plan_form(s)
        plan['bar_assignments'][0].update(pattern_id='P4_SYNC_GROOVE',thin=True)
        with patch('piano_v2_arrange.plan_form',return_value=plan):
            a=arrange_piano_v2(s)
        right=[r for r in a.notes if r['measure']==1 and r['hand']=='right']
        self.assertEqual(len({n['on_tick'] for n in right}),6)
        self.assertGreater(len([n for n in a.notes if n['measure']==1]),4)
        self.assertTrue(all(n['pitch_midi']!=64 for n in right))

    def test_progressive_load_keeps_pulses(self):
        s=score([])
        b=s.actual_measure_timeline[0]
        pattern=load_patterns()['P4_SYNC_GROOVE']
        def actions(**opts):
            return [r for r in realize_bar(b,s.chords[:1],pattern,**opts) if r['hand']=='right']
        normal=actions()
        thin=actions(thin=True,progressive=True)
        self.assertEqual([e['on_tick'] for e in thin],[e['on_tick'] for e in normal])
        self.assertEqual(len(thin),6)
        self.assertTrue(all(e['token']=='D' for e in thin))
        self.assertLess(len(actions(thin=True)),len(thin))


class Foreground(TestCase):
    def evidence(self):
        section=dict(section_id='passage',kind='interlude',start_tick=0,end_tick=3840,
                     start_seconds=0.,end_seconds=4.,section_status='analyzed_active')
        low=[observed(i,i*120,(48,55,52,55)[i%4],'guitar',120) for i in range(32)]
        s=score(low,leader='guitar',mode='cross_adapt',style='picking',sections=[section])
        return s,low

    def test_secondary_line_over_dense_picking_and_both_instruments(self):
        s,low=self.evidence()
        upper=observed(100,120,79,'synth_lead',1200)
        s.polyphonic_ir['inner_voices']=[dict(event_id='hidden',family='wind_brass',pitch_midi=77,
                start_seconds=1.375,end_seconds=2.625,views=['other_mid','acc_mid'],rise_dom=.9,
                rel_e=.35,section_id='passage')]
        phrases=shared.foreground_phrases(low+[upper],s.polyphonic_ir,[],s.gate,s.clock)
        phrase,=phrases
        self.assertEqual([n['pitch_midi'] for n in phrase['events']],[79,77])
        self.assertTrue(phrase['score']>2)
        s.accompaniment_v38['plan']['foreground_phrases']=phrases
        a=arrange_piano_v2(s)
        self.assertEqual([(n['on_tick'],n['pitch_midi']) for n in a.notes if n.get('origin')=='foreground'],
                         [(120,79),(1320,77)])
        self.assertTrue(any(n.get('origin')=='foreground_bass' for n in a.notes))
        leads=[dict(id=str(i),start_tick=i*120,end_tick=i*120+120) for i in range(1,21)]
        dropped=[]
        shared.guitar_foreground(leads,dropped,phrases,[])
        self.assertEqual(len(dropped),20)
        from instrumental_fingerstyle_v2 import plan_positions
        plan_positions(dict(configuration=dict(capo_fret=3)),s.clock,[],leads,s.actual_measure_timeline)
        self.assertEqual([n['pitch_midi'] for n in leads],[79,77])
        self.assertTrue(all(n['string']<=2 for n in leads))
        self.assertEqual([n['end_tick'] for n in leads],[1320,2520])

    def test_legato_requires_anchor_contrast_views_and_no_harmonic(self):
        s,low=self.evidence()
        anchor=observed(80,480,79,'wind_brass',1440)
        neighbor=observed(81,1920,77,'wind_brass',360,rise_db=.7,contrast_db=6)
        before=observed(82,120,81,'wind_brass',360,rise_db=.3,contrast_db=7)
        def pitches(rows,voices=()):
            lines=shared.foreground_phrases(low+rows,s.polyphonic_ir,voices,s.gate,s.clock)
            return [n['pitch_midi'] for line in lines for n in line['events']]
        self.assertEqual(pitches([before,anchor,neighbor]),[81,79,77])
        self.assertEqual(pitches([before,neighbor]),[])
        for bad in (dict(neighbor,contrast_db=4.9),dict(neighbor,views=['only']),
                    dict(neighbor,family='organ'),dict(neighbor,pitch=70)):
            self.assertEqual(pitches([anchor,bad]),[79])
        self.assertEqual(pitches([anchor,neighbor,observed(83,1920,65,'guitar',480)]),[79])
        self.assertEqual(pitches([anchor,neighbor],[dict(start_tick=1920,end_tick=2160,
                                                         kind='wordless_vocal')]),[79])

    def sustained_source(self,original=False):
        s,low=self.evidence()
        fg=observed(100,0,79,'synth_lead',2520)
        phrase,=shared.foreground_phrases(low+[fg],s.polyphonic_ir,[],s.gate,s.clock)
        s.accompaniment_v38['plan']['foreground_phrases']=[phrase]
        if original:
            for r in low:
                r['family']='piano'
            for b in s.accompaniment_v38['plan']['bars']:
                b.update(leader='piano',style='other')
                b['routes']['piano']['mode']='original_plus_lead'
        return s,phrase

    def test_long_foreground_keeps_lower_piano_or_transfer(self):
        for original in (False,True):
            s,phrase=self.sustained_source(original)
            shared_plan=s.accompaniment_v38['plan']
            extra=observed(90,1200,76,'piano' if original else 'guitar',120)
            s.accompaniment_v38['observations']['events'].append(extra)
            shared_plan['attacks'].append(90)
            a=arrange_piano_v2(s)
            lead,=[n for n in a.notes if n.get('origin')=='foreground']
            self.assertEqual((lead['hand'],lead['pitch_midi'],lead['on_tick'],lead['written_end_tick']),
                             ('right',79,0,2520))
            sounding,=[n for n in piano.simulate_sounding_spans(a.notes,a.pedal,s.clock) if n['id']==lead['id']]
            self.assertGreaterEqual(sounding['sound_end_tick'],lead['written_end_tick'])
            self.assertLess(s.clock.seconds(2520)-s.clock.seconds(lead['key_up_tick']),.46)
            support=[n for n in a.notes if n.get('under_foreground')]
            self.assertTrue(all(n['pitch_midi']<=74 and n['velocity']<lead['velocity'] for n in support))
            self.assertTrue(any(55<=n['pitch_midi']<=74 for n in support))
            pulses=sorted({0,2520,*(n['on_tick'] for n in support)})
            self.assertLessEqual(max(y-x for x,y in zip(pulses,pulses[1:])),240)
            self.assertTrue(validate_playability(a.notes,s.clock,pedal=a.pedal)['valid'])
            self.assertEqual(len(notation(s,a)),len(s.actual_measure_timeline))

    def test_foreground_cannot_create_onsets_without_evidence_or_gate(self):
        s,phrase=self.sustained_source()
        s.gate['texture_onset_intervals']=[dict(start_tick=0,end_tick=720)]
        a=arrange_piano_v2(s)
        self.assertFalse([n for n in a.notes if n.get('under_foreground') and n['on_tick']>=720])
        s.accompaniment_v38['observations']['events']=[]
        self.assertEqual([n.get('origin') for n in arrange_piano_v2(s).notes],['foreground'])

    def test_guitar_positions_keep_held_string_and_backing(self):
        from instrumental_fingerstyle_v2 import plan_positions,foreground_backing
        s,phrase=self.sustained_source()
        bars=s.actual_measure_timeline
        g=dict(configuration=dict(capo_fret=3))
        leads=[dict(id=str(t),source_melody_id='low'+str(t),source_request_pitch_midi=p,
                    start_tick=t,end_tick=t+120,source_attack_seconds=s.clock.seconds(t))
               for t,p in ((0,55),(120,62),(240,77),(480,58),(2760,55))]
        dropped=[]
        backing=shared.guitar_foreground(leads,dropped,[phrase],[])
        self.assertEqual([n['start_tick'] for n in backing],[120,480])
        self.assertEqual([n['source_id'] for n in dropped],['low0','low240'])
        self.assertEqual(leads[-1]['start_tick'],2760)
        positions=plan_positions(g,s.clock,[],leads[:1],bars)
        fg=leads[0]
        chords=[dict(c,frets={2:0,3:0,4:0}) for c in s.chords]
        def play(allowed):
            return foreground_backing(g,s.clock,bars,chords,positions,leads[:1],[],backing,
                                      s.accompaniment_v38,s.gate,allowed,{})
        notes=play(s.gate['texture_onset_intervals'])
        self.assertTrue(all(n['string']!=fg['string'] and n['pitch_midi']<=fg['pitch_midi']-5 for n in notes))
        self.assertEqual(fg['end_tick'],2520)
        pulses=sorted({0,2520,*(n['start_tick'] for n in notes)})
        self.assertLessEqual(max(y-x for x,y in zip(pulses,pulses[1:])),240)
        self.assertEqual(play([]),[])
        for state in ('ringout','ambient_rest','lead_only'):
            s.gate['timeline_v38'][0]['state']=state
            self.assertEqual(play(s.gate['texture_onset_intervals']),[])

    def test_shared_foreground_routes_and_digest(self):
        s,low=self.evidence()
        rows=low+[observed(100,240,81,'wind_brass',1440)]
        route=dict(start_tick=0,end_tick=1920,leader='guitar',routes=dict(
            guitar=dict(mode='original_mirror'),piano=dict(mode='cross_adapt')))
        plan=sealed(bars=[route],halves=[deepcopy(route)],phrases=[deepcopy(route)],voice=[],clock_digest='clock')
        base=sealed(plan=plan,observations=dict(events=rows))
        new=shared.bind_foreground(base,s.polyphonic_ir,s.gate,s.clock)
        self.assertEqual(new['plan']['bars'][0]['routes']['guitar']['mode'],'original_plus_lead')
        self.assertEqual(new['plan']['halves'][0]['routes']['piano']['mode'],'synthesis')
        self.assertEqual(new['plan']['digest'],s.gate['shared_plan_digest'])
        self.assertEqual(shared.bind_foreground(base,s.polyphonic_ir,s.gate,s.clock,new),new)
        bad=deepcopy(new)
        bad['plan']['foreground_phrases'][0]['events'][0]['pitch_midi']+=1
        with self.assertRaises(ValueError):
            shared.bind_foreground(base,s.polyphonic_ir,s.gate,s.clock,bad)

    def test_harmonics_and_singing_veto(self):
        s,low=self.evidence()
        for interval in (12,19,24):
            foundation=observed(100,0,60,'guitar',1440)
            harmonic=observed(101,0,60+interval,'wind_brass',1440)
            self.assertFalse(shared.foreground_phrases(low+[foundation,harmonic],s.polyphonic_ir,[],s.gate,s.clock))
        for kind in ('lyric_vocal','wordless_vocal'):
            sung=[dict(start_tick=0,end_tick=3840,kind=kind)]
            self.assertFalse(shared.foreground_phrases(low+[observed(120,120,79,'synth_lead',1800)],
                                                       s.polyphonic_ir,sung,s.gate,s.clock))
        self.assertFalse(shared.foreground_phrases(low+[observed(110,0,78,'synth_lead',360)],
                                                   s.polyphonic_ir,[],s.gate,s.clock))


class GuitarContinuity(TestCase):
    def test_edge_and_strings_in_a_picking_phrase(self):
        def run(pick):
            assignments=[]
            roles=[]
            stats={}
            for i in range(5):
                t=i*1920
                assignments.append(dict(start_tick=t,end_tick=t+1920,measure=i+1,ranges=[[t,t+1920]],
                                        pattern_id='old',realization_kind='template',guitar_observed=True))
                roles.append(dict(start_tick=t,leader='strings_ensemble' if pick and i==2 else 'guitar',
                              style='picking' if pick else 'strum',routes=dict(guitar=dict(mode='original_mirror'))))
                hit=not pick and 0<i<4
                stats[i+1]=dict(rms=.06,valid=True,strong_drums=False,ge2=3 if hit else 0,
                                ge3=2 if hit else 0,r2=.8,r3=.6,chord_match=.8,onsets=[0,480,960] if hit else [],
                                guitar_share=.12 if pick and i==2 else .8,strings_share=.83 if pick and i==2 else .02,
                                mix_guitar_share=.6,slots=[])
            guitar.smooth(assignments,stats,dict(bars=roles,gate=[]))
            return assignments
        self.assertTrue(all(b['realization_kind']=='source_picking' for b in run(True)))
        self.assertTrue(all(b['realization_kind']=='transcribed_strum' for b in run(False)))

    def test_nominal_band_stays_in_sweep_phrase(self):
        bars=[dict(measure=i+1,start_tick=t,end_tick=t+1920,ranges=[[t,t+1920]],
                   pattern_id='old',realization_kind='template',nominal_strum=i in (1,2,3))
              for i,t in enumerate(range(0,9600,1920))]
        routes=[dict(start_tick=b['start_tick'],leader='guitar',style='strum') for b in bars]
        stats={n:dict(rms=.16,valid=True,strong_drums=True,drum_ratio=.519,ge2=2,ge3=0,
                       r2=.28,r3=.0,chord_match=.67,onsets=[0,480],guitar_share=.36,
                       mix_guitar_share=.22,slots=[0,480]) for n in range(1,6)}
        guitar.smooth(bars,stats,dict(bars=routes,gate=[]))
        self.assertTrue(all(b['realization_kind']=='transcribed_strum' for b in bars))
        self.assertEqual([b['continuity_reason'] for b in bars[1:4]],['accepted_transcription']*3)

    def test_nominal_drum_window_not_changed_by_wordless(self):
        old=[dict(kind='vocal',start_tick=0,end_tick=1920),dict(kind='interlude',start_tick=1920,end_tick=3840)]
        new=[old[0],dict(old[1],kind='vocal',wordless_vocal=True)]
        project=dict(shared_analysis=dict(sections=new),accompaniment_v38=dict(plan=dict(structure=old,effective_sections=new)))
        bars=[dict(measure=i+1,start_tick=t,end_tick=t+1920,full=True,ranges=[[t,t+1920]]) for i,t in enumerate((0,1920))]
        def qualify(view,copied,*args,**kwargs):
            self.assertEqual(view['shared_analysis']['sections'],old)
            self.assertEqual([r['measure'] for r in copied],[1])
            return dict(bar_assignments=[dict(copied[0],realization_kind='transcribed_strum')])
        with patch.object(guitar.legacy,'plan_song',side_effect=qualify):
            self.assertEqual(guitar.nominal_strums(project,bars,{},'test',{},{}),{1})
        self.assertEqual(project['shared_analysis']['sections'],new)

    def test_partial_bar_bridge_replaces_only_automatic_notes(self):
        for begin,end,offset,lock in ((0,960,0,False),(960,1920,0,False),
                                      (1020,1920,60,False),(1020,1920,60,True)):
            v = m1.original()
            events=[observed(i,i*240,(48,55,61,55)[i%4],'guitar') for i in range(8)]
            source=score(events,leader='guitar',mode='cross_adapt',style='picking')
            snap=source.accompaniment_v38
            inst=dict(kind='outro',section_id='instrument',start_tick=end if not begin else 0,
                      end_tick=begin or 1920,
                      section_status='analyzed_active')
            sung=dict(kind='vocal',start_tick=begin,end_tick=end)
            snap['plan'].update(effective_sections=[inst,sung],voice=[])
            t=begin-offset
            old=dict(id='template',start_tick=t,end_tick=t+120,default_action_id='old',section='vocal',
                     role='harmony',locked=lock)
            g=dict(notes=[old],configuration=dict(capo_fret=0),default_pattern_actions=[dict(id='old',start_tick=t,
                   note_ids=['template'])],attack_events=[dict(start_tick=t,note_ids=['template'])],
                   default_right_hand_plan=dict(bar_assignments=[dict(measure=1,start_tick=0,end_tick=1920,
                   realization_kind='template',pattern_id='old',ranges=[[begin,end]])]))
            p=dict(arrangements=dict(guitar=g),shared_analysis=dict(sections=[inst,sung]),
                   accepted_vocal_project=v,accompaniment_v38=snap,
                   harmony_v2=dict(measures=[dict(start_tick=0,end_tick=1920,
                                  events=[dict(at=0,end_at=1920,chord_id='chord',frets={})])]))
            ir=dict(sections=[inst],lead_voice=[],inner_voices=[])
            guitar.bridge(p,source.gate,ir)
            if lock:
                self.assertIn(old,g['notes'])
                self.assertFalse(any(n.get('source_picking_ref') for n in g['notes'] if n['section']=='vocal'))
                continue
            self.assertFalse(any(a.get('id')=='old' for a in g['default_pattern_actions']))
            self.assertTrue(all('source_picking_ref' in n for n in g['notes']))
            self.assertEqual(len(g['notes']),8)
            self.assertEqual(g['default_right_hand_plan']['bar_assignments'][0]['realization_kind'],'source_picking')
            self.assertEqual({n['section'] for n in g['notes']},{'vocal','outro'})

    def test_partial_vocal_spans_use_source_notes(self):
        s=score([observed(i,240*i,(48,55,61,55)[i%4],'guitar') for i in range(8)],
                leader='guitar',mode='cross_adapt',style='picking')
        plan=dict(bar_assignments=[dict(measure=1,realization_kind='source_picking')])
        p=dict(arrangements=dict(guitar=dict(configuration=dict(capo_fret=0),notes=[])),
               accepted_vocal_project=s.accepted_vocal_project,accompaniment_v38=s.accompaniment_v38,
               harmony_v2=dict(measures=[dict(events=[dict(at=0,end_at=1920,chord_id='chord',frets={})])]))
        for x,y in ((0,960),(960,1920)):
            events,played=guitar._play(p,plan,[[x,y]])
            self.assertEqual([n['start_tick'] for n in played],list(range(x,y,240)))
            self.assertTrue(all(n['realization_kind']=='source_picking' for n in events))


class Protocol(TestCase):
    def test_snapshot_replay_and_tamper(self):
        from accompaniment_export import write_midi
        from score_audio_delivery import delivery_parts
        from piano_v2_source import _source
        from piano_v2_stage import _pack_source,unpack
        root=Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(root),SMG_YOURMT3_EXPECTED='',
                                     SMG_YOURMT3_POLICY='required'))
        make=fixtures.cache_fixture
        def cache(folder):
            src,path=make(folder)
            src['vocals']=dict(src['other'])
            payload=json.loads(gzip.decompress(path.read_bytes()))
            for rows in payload['tracks'].values():
                for n in rows:
                    n.update(family='piano',program=0)
            path.write_bytes(gzip.compress(json.dumps(payload).encode(),mtime=0))
            return src,path
        with patch.object(fixtures,'cache_fixture',cache):
            p,_=fixtures.generate(root,'3.8')
        track,v,bars=delivery_parts(p)
        midi=root/'test.mid'
        write_midi(midi,track,v)
        s=_source('test',deepcopy(p),bars,dict(mode='single'),midi.read_bytes())
        a=arrange_piano_v2(s).to_dict()
        self.assertTrue(a['notes'] and all(n['origin']=='piano_original' for n in a['notes']))
        digest=sha256(json.dumps(a,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        packet=root/'source.gz'
        packet.write_bytes(_pack_source(s,a,{},digest))
        raw=json.loads(gzip.decompress(packet.read_bytes()))
        with patch('soundfile.SoundFile',side_effect=AssertionError),patch('polyphonic_ir_v3.load_ymt3_cache',side_effect=AssertionError):
            saved,played=unpack(packet)
            self.assertEqual(played.notes,a['notes'])
            self.assertEqual(_digest(arrange_piano_v2(saved).to_dict()),_digest(a))
        for field in ('original','changes','route','notes','actions','harmony','recompute','inner'):
            bad=deepcopy(raw)
            if field in ('original','changes'):
                bad[piano.KEY][field].append({})
            elif field=='route':
                bad[shared.KEY]['plan']['foreground_phrases'].append({})
            elif field=='notes':
                bad['arrangement']['notes'][0]['pitch_midi']+=1
            elif field=='actions':
                bad['guitar_actions_v38'].append({})
            elif field=='inner':
                bad['polyphonic_ir']['inner_voices'].append({})
            elif field=='recompute':
                # 改写简化记录并重新计算外层和内部摘要，仍要由原始输入重新生成才可接受。
                bad['arrangement']['fallback_log'].append(dict(step=4,action='fake'))
                data=bad[piano.KEY]
                data['changes']=bad['arrangement']['fallback_log']
                data['digest']=_digest({k:v for k,v in data.items() if k!='digest'})
                bad['arrangement']['form_plan'][piano.KEY]=data
                bad['arrangement_sha256']=sha256(json.dumps(bad['arrangement'],ensure_ascii=False,
                                                      separators=(',',':')).encode()).hexdigest()
            else:
                bad['harmony_v2']['measures'][0]['events'][0]['root_pc']=3
            packet.write_bytes(gzip.compress(json.dumps(bad).encode()))
            with self.assertRaises(ValueError,msg=field):
                unpack(packet)
