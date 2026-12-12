"""Instrumental transaction tests with explicit acoustic evidence and a projected bar grid."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

import instrumental_arrangement_v2 as layer
from accompaniment_analysis import SongClock
from accompaniment_arrange import TUNING
from instrumental_fingerstyle_v2 import phrase_and_accent, pulse
from test_instrumental_rhythm_v2 import note, score


def fixture(notes=(), **kwargs):
    project = score(list(notes), **kwargs)
    guitar = project['arrangements']['guitar']
    guitar.update(instrument='guitar', hand_positions=[])
    guitar['configuration']['maximum_fret'] = 20
    end = project['accepted_vocal_project']['statistics']['total_ticks']
    project['shared_analysis']['sections'][0].update(start_seconds=0., end_seconds=end/960)
    project['harmony_v2'].update(digest='initial', key_segments=[])
    for h in guitar['readable_harmony']:
        h['key'] = {'tonic_pc':0}
    return project


def span(start, end):
    return dict(start_tick=start,end_tick=end,start_seconds=start/960,end_seconds=end/960,
                section='intro',section_id='intro1')


def observed(t, pitch, duration=205, strength=.8):
    return dict(id=f'source_{t}',pitch_midi=pitch,source_start_seconds=t/960,
                source_end_seconds=(t+duration)/960,onset_strength=strength,relative_peak=strength,
                voice_weight=strength,section_id='intro1')


def rebuild(project,notes,allowed=(),rests=(),ring=()):
    gates = dict(allowed_onset_intervals=list(allowed),rest_intervals=list(rests),ringout_intervals=list(ring),
                 digest='audio_gate',source_bindings={'mix':{'sha256':'fixture'}})
    raw = dict(notes=notes,digest='pitch_frames',bindings={'fixture':True})
    with patch.object(layer,'build_entry_gate',return_value=gates), patch.object(layer,'extract_melody',return_value=raw):
        return layer.rebuild_instrumentals_v2(project)


class InstrumentalArrangementTests(TestCase):
    def test_measured_attack_reopens_a_chord_under_a_decaying_melody(self):
        import numpy as np
        from instrumental_entry_gate import _backing_activity
        p = fixture()
        clock = SongClock(p['accepted_vocal_project'])
        t = np.arange(0, 1.51, .01)
        bands = np.ones((len(t),88))
        c = dict(times=t, band=bands, rms=np.full(len(t),.04), song_level=.1)
        states = [(0,.2,'rest'),(.2,.4,'allowed_onset'),(.4,1.05,'ringout'),(1.05,1.5,'allowed_onset')]
        chords = [dict(start_tick=960,root_pc=10,quality='',bass_pc=10)]
        def gate():
            return _backing_activity({'other':c},{'other':[.25,1.1]},states,chords,clock)[0]
        self.assertEqual(gate(), states)
        bands[(.94<=t)&(t<1.12),46-21] = 6.
        revised = gate()
        self.assertEqual(revised[0], states[0])
        self.assertEqual(next(kind for begin,end,kind in revised if begin<=.99<end),'allowed_onset')
        self.assertEqual(next(kind for begin,end,kind in revised if begin<=.87<end),'ringout')

    def test_brief_same_string_return_changes_fingering_without_losing_pitch(self):
        from instrumental_fingerstyle_v2 import plan_positions
        p = fixture()
        g = p['arrangements']['guitar']
        g['configuration']['capo_fret'] = 1
        clock = SongClock(p['accepted_vocal_project'])
        def place(passing):
            ts = (0,480,480+passing)
            ns = [dict(start_tick=t, end_tick=t+120, source_attack_seconds=clock.seconds(t),
                       source_request_pitch_midi=m, section_id='i', onset_strength=.8, relative_peak=.7)
                  for t,m in zip(ts,(65,73,65))]
            plan_positions(g,clock,[],ns,p['accepted_vocal_project']['timing']['measure_timeline'])
            self.assertEqual([n['pitch_midi'] for n in ns],[65,73,65])
            return [(n['string'],n['fret']) for n in ns]
        self.assertEqual(place(480),[(1,0),(1,8),(1,0)])
        self.assertNotEqual(place(120),[(1,0),(1,8),(1,0)])

    def test_minimum_lead_duration_and_unaligned_rest_cap(self):
        p = fixture()
        clock = SongClock(p['accepted_vocal_project'])
        ns = [observed(240,67,61), observed(720,69,340), observed(1080,70,60)]
        bars = p['accepted_vocal_project']['timing']['measure_timeline']
        rows = layer._lead_rows(ns,[span(0,1105)],[span(1105,1920)],
                                p['shared_analysis']['sections'],[],bars,clock)
        self.assertEqual([(n['start_tick'],n['end_tick']) for n in rows],[(240,360),(720,1080)])
        self.assertAlmostEqual(rows[0]['source_end_seconds'],301/960)

    def test_one_grid_slot_keeps_a_strong_earlier_voice_if_its_band_still_sounds(self):
        p = fixture()
        clock = SongClock(p['accepted_vocal_project'])
        first = dict(observed(450,67,70,.90),source_band_end_seconds=900/960)
        later = observed(520,65,200,.94)
        args = ([span(0,1920)],[],p['shared_analysis']['sections'],[],
                p['accepted_vocal_project']['timing']['measure_timeline'],clock)
        rows = layer._lead_rows([first,later],*args)
        self.assertEqual([(n['start_tick'],n['source_request_pitch_midi']) for n in rows],[(480,67)])
        self.assertEqual(rows[0]['source_end_seconds'],900/960)
        first['source_band_end_seconds']=505/960
        rows = layer._lead_rows([first,later],*args)
        self.assertEqual([n['source_request_pitch_midi'] for n in rows],[65])

    def test_absent_audio_skips_synthetic_project_without_mutation(self):
        p=fixture([note(0)])
        old=deepcopy(p)
        self.assertEqual(layer.rebuild_instrumentals_v2(p)['status'],'no_audio_or_cache')
        self.assertEqual(p,old)

    def test_locked_whole_song_and_piano_short_circuits(self):
        for p in ({'right_hand_selection':{'digest':'x'}},{'arrangements':{'piano':{}}}):
            original=deepcopy(p)
            layer.rebuild_instrumentals_v2(p)
            self.assertEqual(p,original)

    def test_rest_clears_whole_and_half_bar_then_replays(self):
        p=fixture([note(0),note(240),note(1920)],count=2)
        notes=[observed(2880,67)]
        def run():
            return rebuild(p,notes,[span(2880,3840)],[span(0,2880)])
        r=run()
        self.assertEqual([h['name'] for h in p['arrangements']['guitar']['readable_harmony']],['N.C.','N.C.','C'])
        self.assertEqual(p['harmony_v2']['measures'][0]['events'],[])
        self.assertEqual(p['harmony_v2']['measures'][1]['events'][0]['at'],960)
        self.assertFalse(any(e['start_tick']<2880 for e in p['arrangements']['guitar']['attack_events']))
        previous=deepcopy(p)
        self.assertEqual(r,run())
        self.assertEqual(p,previous)
        newer=rebuild(p,notes,[span(0,3840)])
        self.assertNotEqual(newer['digest'],r['digest'])
        self.assertEqual([h['name'] for h in p['arrangements']['guitar']['readable_harmony']],['C','C'])
        self.assertEqual(p['harmony_v2']['digest'],'initial')

    def test_validation_error_after_chord_cleanup_rolls_back_entire_project(self):
        p=fixture([note(0)])
        old=deepcopy(p)
        with patch.object(layer,'validate_playability',return_value={'valid':False,'errors':['injected']}):
            with self.assertRaisesRegex(ValueError,'injected'):
                rebuild(p,[observed(960,67)],[span(960,1920)],[span(0,960)])
        self.assertEqual(p,old)

    def test_mixed_bar_lyrics_events_and_reviewed_note_stay_equal(self):
        sung=note(960,string=1,length=710,reviewed_pluck_id='review')
        p=fixture([note(0),sung])
        sec=p['shared_analysis']['sections'][0]
        sec.update(end_tick=960,end_seconds=1.)
        p['shared_analysis']['sections'].append(dict(kind='vocal',start_tick=960,end_tick=1920,
                                                    start_seconds=1.,end_seconds=2.))
        voiced=dict(start_tick=960,end_tick=1650,lyric_index=0,start_seconds=.875,end_seconds=1.8)
        p['accepted_vocal_project']['quantized_notes']=[voiced]
        event=dict(start_tick=960,note_ids=[sung['id']],manual=True)
        p['arrangements']['guitar']['attack_events']=[event]
        rebuild(p,[observed(480,82,1000)],[span(360,960)],[span(0,360)])
        g=p['arrangements']['guitar']
        self.assertIn(sung,g['notes'])
        self.assertIn(event,g['attack_events'])
        self.assertTrue(all(n['end_tick']<=960 for n in g['notes'] if n.get(layer.NAME)))

    def test_joint_octave_and_optional_unison_on_shifted_pickup(self):
        p=fixture([note(360,string=3)],pickup_ticks=360,count=3)
        p['arrangements']['guitar']['configuration']['capo_fret']=1
        notes=[observed(t,k) for t,k in [(0,87),(360,80),(1320,77),(1800,79),(2280,80),(2760,82),(3240,84)]]
        r=rebuild(p,notes,[span(0,4200)])
        lead=[n for n in r['diagnostics'] if n['role']=='instrumental_melody']
        self.assertEqual([(n['string'],n['fret']) for n in lead[:2]],[(2,3),(3,0)])
        self.assertEqual([n['start_tick'] for n in lead],[0,360,1320,1800,2280,2760,3240])
        self.assertTrue(all(b['pitch_midi']>a['pitch_midi'] for a,b in zip(lead[2:],lead[3:])))
        self.assertLessEqual(max(n['fret'] for n in r['diagnostics']),12)
        for n in lead:
            same=[x for x in r['diagnostics'] if x['start_tick']==n['start_tick'] and x['pitch_midi']==n['pitch_midi']]
            self.assertEqual(same,[n])

    def test_compound_pulse_dynamic_and_ringout(self):
        for meter,beat in [((3,4),480),((6,8),720)]:
            p=fixture(meter=meter,count=2)
            bars=p['accepted_vocal_project']['timing']['measure_timeline']
            self.assertEqual(pulse(bars[1]),(beat,bars[1]['start_tick']))
            notes=[observed(t,k,dyn,strength) for t,k,dyn,strength in
                   ((0,67,600,.97),(beat,65,125,.2),(1440,67,1000,.93))]
            r=rebuild(p,notes,[span(0,1560)],ring=[span(1560,2880)])
            lead=[n for n in r['diagnostics'] if n['role']=='instrumental_melody']
            self.assertEqual([n['melody_accent'] for n in lead],[True,False,True])
            self.assertGreater(lead[0]['velocity'],lead[1]['velocity'])
            self.assertGreater(lead[-1]['end_tick'],1560)
            self.assertTrue(all(n['start_tick']<1560 for n in r['diagnostics']))

    def test_cross_bar_phrase_and_fixed_string_sustain(self):
        p=fixture(count=3,pickup_ticks=360)
        locked=note(0,string=1,length=700,locked=True)
        p['arrangements']['guitar']['notes']=[locked]
        r=rebuild(p,[observed(720,64),observed(960,65)],[span(0,4200)])
        self.assertIn(locked,p['arrangements']['guitar']['notes'])
        self.assertIn(locked['id'],r['protected_note_ids'])
        self.assertLessEqual(r['physical']['maximum_guitar_position_movement_frets_per_second'],24)
        bars=p['accepted_vocal_project']['timing']['measure_timeline']
        notes=[dict(source_request_pitch_midi=64+i,start_tick=t,end_tick=t+120,onset_strength=.55,
                    relative_peak=.55,section_id='intro1') for i,t in enumerate((240,360,480))]
        phrase_and_accent(notes,bars)
        self.assertEqual(len({n['phrase_id'] for n in notes}),1)

    def test_locked_and_selected_action_excluded_from_gate(self):
        locked=note(240,string=1,length=240)
        p=fixture([locked])
        g=p['arrangements']['guitar']
        g['locked_note_ids']=[locked['id']]
        action=dict(start_tick=240,end_tick=480,note_ids=[locked['id']],kind='pluck')
        g['selected_pattern_actions']=[action]
        r=rebuild(p,[],rests=[span(0,1920)])
        self.assertIn(locked,p['arrangements']['guitar']['notes'])
        self.assertEqual([(x['start_tick'],x['end_tick']) for x in r['rest_intervals']],[(0,240),(480,1920)])
        self.assertEqual(p['arrangements']['guitar']['selected_pattern_actions'],[action])

    def test_offline_replay_requires_matching_recording_and_invalidates_stage_b(self):
        p=fixture()
        r=rebuild(p,[observed(960,67)],[span(960,1920)],[span(0,960)])
        p['instrumental_rhythm_v2']={'arrangement_digest':r['digest']}
        offline=layer.rebuild_instrumentals_v2(p)
        self.assertEqual(offline['diagnostics'],r['diagnostics'])
        self.assertEqual(offline['evidence_mode'],'bound_offline_replay')
        self.assertNotIn('instrumental_rhythm_v2',p)
        p['shared_analysis']['input_binding']={'recording':'different'}
        before=deepcopy(p)
        with self.assertRaisesRegex(ValueError,'录音绑定'):
            layer.rebuild_instrumentals_v2(p)
        self.assertEqual(before,p)

    def test_external_harmony_revision_and_newly_locked_melody(self):
        p=fixture()
        evidence=[observed(240,67),observed(960,64)]
        r=rebuild(p,evidence,[span(0,1920)])
        guitar=p['arrangements']['guitar']
        locked=deepcopy(next(n for n in guitar['notes'] if n['role']=='instrumental_melody'))
        guitar['locked_note_ids']=[locked['id']]
        p['harmony_v2']['digest']='external'
        again=rebuild(p,evidence,[span(0,1920)])
        self.assertEqual(again['result_harmony_digest'],'external')
        self.assertIn(locked,p['arrangements']['guitar']['notes'])
        self.assertIn(locked['id'],again['protected_note_ids'])

    def test_exact_repeat_uses_same_strings_and_different_pickup_survives(self):
        p=fixture(count=3)
        motif=[(0,67),(480,64),(960,65),(1440,67)]
        evidence=[observed(a+t,k) for a in (0,1920,3840) for t,k in motif]
        evidence.append(observed(3960,69,120,.96))
        r=rebuild(p,evidence,[span(0,5760)])
        def bedding(start):
            return [(n['start_tick']-start,n['string']) for n in r['diagnostics']
                    if start<=n['start_tick']<start+1920 and n['role']!='instrumental_melody']
        self.assertTrue(bedding(0))
        self.assertEqual(bedding(0),bedding(1920))
        self.assertTrue(any(n['start_tick']==3960 and n['role']=='instrumental_melody' for n in r['diagnostics']))
