"""Protocol 8 guitar articulation, exports, piano transfer and offline replay."""
from contextlib import ExitStack
from copy import deepcopy
import gzip
from hashlib import sha256
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch
import xml.etree.ElementTree as ET

import numpy as np
import soundfile as sf

from accompaniment_analysis import SongClock
from accompaniment_export import parse_musicxml_notes, write_midi
from accompaniment_plan_v38 import KEY
from audit_piano_v2 import _music
from default_guitar_realization import solve_default_fingers
from default_guitar_song_plan_v27 import _fit_legacy_spacing, _play, _sources, fine_picking_ticks, verify_picking
from export_timing_revision import build_xml, render_row
from guitar_finger_continuity import validate_finger_continuity
from guitar_pattern_performance import performance_notes, validate_xml_techniques
from guitar_performance_actions import performance_layers, project_legato, relative_rows, validate_effective_bindings
from guitar_technique_notation import read_visible_techniques
from instrumental_finalization_v2 import _performance_data, replay_final_project, require_project_policy
from instrumental_techniques import plan_instrumental_techniques_v2
from piano_original_v38 import material, verify_guitar_projection, verify_source_note
from piano_v2_source import guitar_source_actions
import polyphonic_ir_v3 as polyphonic
from printed_guitar_baseline import _rebuild_bindings
from score_audio_delivery import SAMPLE_RATE, audio_frames, delivery_parts, synthesize_guitar_samples
from score_export import key_definition
from test_accompaniment_v310 import clock_at
from test_accompaniment_v311_wave1 import BAR, PHRASE, RATE, extract, observation, probe, relabel, repeated, run, sound
from test_accompaniment_v39 import piano_fixture, window
import test_default_guitar_strum_replay as pipeline_fixture
from test_harmony_v2_round3 import fixture


def arrangement(clock, shared, rows, truth=None, probes=(), *, capo=1):
    project = fixture(len(clock.project['timing']['measure_timeline']))
    project['accepted_vocal_project'] = clock.project
    clock.project.setdefault('title', '合成指弹测试')
    clock.project.setdefault('tempo_events', [dict(tick=0, bpm=clock.mapping.tempo_at(0))])
    clock.project['notation'].update(key=key_definition('C'), jianpu_reference_midi=60)
    clock.project.setdefault('lyric_mapping', dict(mapped_characters=0, character_count=0))
    project['shared_analysis'].update(shared)
    shared = project['shared_analysis']
    shared.setdefault('input_binding', {}).setdefault('vocal_project_sha256', 'f'*64)
    shared.setdefault('harmony', [])
    shared['sections'] = [dict(r,label=r.get('label','测试段')) for r in shared['sections']]
    project['harmony_v2'] = dict(measures=[dict(events=[]) for _ in clock.project['timing']['measure_timeline']])
    plan = run(clock, shared, rows, rows if truth is None else truth, probes)
    snapshot = project[KEY] = dict(version=8, plan=plan, observations=dict(events=rows, quiet_us=[]))
    gate = dict(timeline_v38=plan['gate'], terminal_start_us=plan['terminal_start_us'],
                quiet_us=[], rest_intervals=[], allowed_onset_intervals=[], texture_onset_intervals=[])
    g = project['arrangements']['guitar']
    g.update(instrument='guitar', notes=[], attack_events=[], default_pattern_actions=[], hand_positions=[],
             fingering_diagrams=[], readable_harmony=[], default_right_hand_policy_version='v2.7',
             instrumental_arrangement_v2=dict(accompaniment_policy_version='3.11'),
             default_right_hand_plan=dict(version=2, policy_version='v2.7', technique_policy_version=2,
                                          bar_assignments=[]))
    g['configuration']['capo_fret'] = capo
    g['default_pattern_actions'], g['notes'] = _play(project, g['default_right_hand_plan'],
                                                      [(0, clock.total_ticks)], gate=gate)
    solve_default_fingers(g, clock.project)
    return project, g, snapshot, gate


def pair_fixture(left, right, *, glide=.06, bass=False, chain=False):
    c = clock_at(.90, 3)
    a = observation(c, 0, 480, left, 55)
    b = observation(c, 1, 540, right, 112)
    rows = [observation(c, 2, 0, 44, 135), a, b, observation(c, 3, 900, 51, 110),
            observation(c, 4, 1140, 57, 115), observation(c, 5, 1440, 56, 150)]
    probes = [probe(a, b, glide=glide)]
    if bass:
        rows.append(observation(c, 6, 540, 46, 160))
    if chain:
        b.update(end_us=b['start_us']+100_000, end_tick=594)
        b['candidates'] = [[v, b['start_us'], b['end_us'], 'guitar', 25] for v in b['views']]
        third = observation(c, 7, 600, left, 110)
        rows.append(third)
        probes.append(probe(b, third))
    return c, *arrangement(c, {}, rows, probes=probes)


def a4_form(guitar, bars):
    from shared_original_picking import note_row, performed

    measures = [dict(notes=[performed(note_row(n, b['start_tick']))
                            for n in guitar['notes'] if b['start_tick'] <= n['start_tick'] < b['end_tick']],
                     grips=[]) for b in bars]
    return dict(version=1, blocks=[dict(starts=[0], length=len(bars), name='测试段')],
                route=[dict(block=0, visit=0)], measures=measures, groups=[], write_repeated_bars=True)


def a4_slide_fixture():
    from accompaniment_arrange import TUNING
    from default_guitar_song_plan_v27 import rebuild_picking_actions

    c = clock_at(.90, 3)
    bars = c.project['timing']['measure_timeline']
    project = fixture(3)
    project['accepted_vocal_project'] = c.project
    project['harmony_v2'] = dict(measures=[dict(events=[]) for _ in bars])
    c.project.update(title='滑弦和横按排版', tempo_events=[dict(tick=0, bpm=67)],
                     lyric_mapping=dict(mapped_characters=0, character_count=0))
    c.project['notation'].update(key=key_definition('C'), jianpu_reference_midi=60)
    c.project['events'] = [dict(id=f"rest-{b['number']}", measure=b['number'], start_tick=b['start_tick'],
                                end_tick=b['end_tick'], pitch_midi=None, type='whole', dots=0, grace=False,
                                kind='rest', duration_ticks=BAR, ties=[]) for b in bars]
    # Shift the recorded three-note interaction by 25,800 ticks to fit the first test bar.
    positions = [(t, 1, 10+(t//60)%2, 2, 60)
                 for a, count in ((0, 6), (BAR, 8), (2*BAR, 8)) for t in range(a, a+60*count, 60)]
    positions += [(360, 4, 4, 3, 240), (540, 5, 5, 4, 60), (600, 5, 7, 4, 60)]
    observations, notes = [], []
    for i, (t, string, fret, finger, length) in enumerate(sorted(positions)):
        pitch = TUNING[string]+fret
        event = observation(c, i, t, pitch, length)
        if t == 360:
            event['rise_db'] = 4.
        observations.append(event)
        notes.append(dict(id=f'source_pick_{t}_{string}', start_tick=t, end_tick=t+length, pitch_midi=pitch,
                          string=string, fret=fret, finger=finger, section='vocal', role='harmony',
                          source='default_right_hand_v2', source_picking_ref=i, picking_measure=t//BAR+1,
                          picking_stop_tick=c.total_ticks, picking_grid=60, chord_id=None, velocity=66))
    a, b = (n for n in notes if n['string'] == 5)
    left, right = a['source_picking_ref'], b['source_picking_ref']
    edge = dict(id=f'legato_{left}_{right}', kind='slide', from_ref=left, to_ref=right, measure=1,
                from_pitch=a['pitch_midi'], to_pitch=b['pitch_midi'],
                evidence=probe(observations[left], observations[right], glide=.9, ratio=.5))
    b['pending_legato'] = dict(ref=edge['id'], from_note_id=a['id'], kind='slide')
    gate = dict(timeline_v38=[dict(start_tick=0, end_tick=c.total_ticks, state='active')], quiet_us=[])
    onsets = [dict(observation_ref=r['id'], start_tick=r['start_tick'], source_start_us=r['start_us'],
                   end_tick=r['end_tick'], pitch=r['pitch'], measure=r['start_tick']//BAR+1) for r in observations]
    snapshot = project[KEY] = dict(version=8, observations=dict(events=observations, quiet_us=[]), plan=dict(
        bars=[dict(bar, measure=bar['number'], picking_grid=60) for bar in bars], guitar_onsets=onsets,
        terminal_start_tick=c.total_ticks, recovery_events=[], recovery_protection=[], replaced_noisy_ids=[],
        legato_candidates=[edge]))
    guitar = project['arrangements']['guitar']
    guitar.update(notes=notes, instrument='guitar', attack_events=[], default_pattern_actions=[], hand_positions=[],
                  readable_harmony=[], default_right_hand_policy_version='v2.7',
                  default_right_hand_plan=dict(version=2, policy_version='v2.7', bar_assignments=[]),
                  fingering_diagrams=[dict(shape_name='D', frets={1:2, 2:3, 3:2, 4:0},
                                           start_tick=360, end_tick=600)])
    rebuild_picking_actions(guitar)
    plan_instrumental_techniques_v2(project)
    verify_picking(guitar, snapshot, gate, c)
    return c, project, guitar, snapshot, gate


def copied_phrase(**probe_settings):
    c = clock_at(.90, 4)
    _, shared, _ = repeated()
    truth = []
    for i in range(4):
        for t, pitch, length in PHRASE[i % 2]:
            t = {600:540, 1560:1500, 1800:1740, 1680:1740, 1200:1260}.get(t, t)
            length = 54 if t in (480,1440) else length
            truth.append(observation(c,len(truth),i*BAR+t,pitch,length))
    missing = 2*BAR+540
    rows = [r for r in truth if r['start_tick'] != missing]
    return c, missing, *arrangement(c, shared, rows, truth, [probe(truth[2], truth[3], **probe_settings)])


def slow_score(count):
    project = fixture(count)
    timing = project['accepted_vocal_project']['timing']
    timing['knots'][-1]['seconds'] = 3.6*count
    for i,b in enumerate(timing['measure_timeline']):
        b.update(start_seconds=3.6*i,end_seconds=3.6*(i+1))
    return project


def picking_cache(root):
    """Real waveforms and four synthetic transcription views of the same fingerpicking."""
    c = SongClock(slow_score(4)['accepted_vocal_project'])
    phrase = ((0,46,136),(240,54,108),(480,58,54),(540,60,118),(900,51,110),(1140,57,110),
              (1440,56,110),(1740,52,110))
    rows = [observation(c,i*len(phrase)+j,i*BAR+t,p,z) for i in range(4) for j,(t,p,z) in enumerate(phrase)]
    wav = root/'other.wav'
    sf.write(wav,sound(c,rows),RATE)
    digest = sha256(wav.read_bytes()).hexdigest()
    binding = polyphonic.cache_policy(digest,digest)
    key = polyphonic.cache_key(binding)
    events = [dict(start=r['start_us']/1e6,end=r['end_us']/1e6,pitch=r['pitch'],family='guitar',program=25)
              for r in rows]
    packet = dict(binding=binding,key=key,schema_version=polyphonic.SCHEMA_VERSION,
                  duration_seconds=c.seconds(c.total_ticks),sample_rate=RATE,channels=1,
                  tracks={v:events for v in polyphonic.VIEWS})
    path = root/f'ymt3_v1_{key}.json.gz'
    path.write_bytes(gzip.compress(json.dumps(packet).encode(),mtime=0))
    return {k:dict(path=str(wav),sha256=digest,offset_seconds=0.) for k in ('other','accompaniment')},path


class JointGuitar(TestCase):
    def test_version_five_picking_window_covers_sustain_and_confirmed_recovery(self):
        from default_guitar_windows_v22 import windows

        p = fixture(2)
        chord = dict(at=0,end_at=BAR,root_pc=0,sounding_name='C',frets={5:3,4:2,3:0,2:1,1:0})
        p['harmony_v2'] = dict(measures=[dict(start_tick=i*BAR,end_tick=(i+1)*BAR,events=[chord]) for i in range(2)])
        p[KEY] = dict(plan=dict(version=5,bars=[dict(measure=1,leader='strings_ensemble',style='picking',
                                                    guitar_backing=dict(continuous_picking=True)),
                                              dict(measure=2,leader='guitar',style='picking',guitar_backing={})],
                                recovery_events=[dict(measure=2)]))
        guitar = p['arrangements']['guitar']
        guitar['notes'] = [dict(id='first',start_tick=BAR-240,end_tick=BAR+120,section='vocal',role='harmony'),
                           dict(id='second',start_tick=2*BAR-240,end_tick=2*BAR+120,section='vocal',role='harmony')]
        self.assertEqual([b['measure'] for b,_,_ in windows(p,precise=True)],[1,2])

    def test_long_foreground_backing_honors_protocol_eight_raw_gate_and_noisy_ids(self):
        from instrumental_fingerstyle_v2 import foreground_backing

        c = clock_at(.60,1)
        rows = [observation(c,0,300,43,170),observation(c,1,480,48,180),observation(c,2,600,45,170)]
        plan = run(c,{},rows,rows)
        plan['replaced_noisy_ids'] = [1]
        plan['guitar_onsets'][0]['start_tick'] = 300
        gate = dict(timeline_v38=[window(0,BAR,state='active')],source_rest_intervals=[window(590,610,c)])
        bars = c.project['timing']['measure_timeline']
        chord = dict(start_tick=0,end_tick=BAR,frets={6:3,5:2,4:0},sounding_name='G',chord_id='g')
        lead = dict(id='lead',start_tick=0,end_tick=1200,foreground_id='f',pitch_midi=64,string=1,fret=0,
                    role='melody',source_request_pitch_midi=64,section='interlude')
        result = foreground_backing(dict(configuration={'capo_fret':0}),c,bars,[chord],[],[lead],[],[],
                                    dict(version=8,plan=plan,observations=dict(events=rows)),gate,[window(0,BAR)],{})
        self.assertEqual([(n['start_tick'],n['backing_source_id']) for n in result],[(300,'observation/0')])

    def test_recovery_promotes_coarse_bar_before_guitar_placement_and_validation(self):
        import accompaniment_plan_v311 as v311

        c = clock_at(.90,4)
        _, shared, _ = repeated()
        fine = {240:300,600:540,960:1020,1560:1500,1800:1740}
        truth = [observation(c, i*20+j,i*BAR+(fine.get(t,t) if i%2==0 else t),p,length)
                 for i in range(4) for j,(t,p,length) in enumerate(PHRASE[i%2])]
        missing = {2*BAR+t for t in fine.values()}
        rows = [r for r in truth if r['start_tick'] not in missing]
        project,guitar,snap,gate = arrangement(c,shared,rows,truth)
        self.assertEqual((snap['plan']['bars'][2]['pass1_picking_grid'],snap['plan']['bars'][2]['picking_grid']),(120,60))
        recovered = {r['start_tick']:r['id'] for r in snap['plan']['recovery_events']}
        self.assertEqual(set(recovered),missing)
        self.assertEqual({n['source_recovery_ref'] for n in guitar['notes'] if 'source_recovery_ref' in n},
                         set(recovered.values()))
        record = extract(c,project['shared_analysis'],rows,truth)
        plan = v311.build(c.project,project['shared_analysis'],record,dict(peaks=[]))
        v311.validate_plan(plan,record,record['acoustic_v311'],c.project)
        plan['bars'][2]['picking_grid'] = 120
        with self.assertRaisesRegex(ValueError,'recovery_events.picking_grid'):
            v311.validate_plan(plan,record,record['acoustic_v311'],c.project)

    def test_picking_verifier_rejects_duplicate_ids_and_consistently_forged_duration(self):
        c,project,guitar,snap,gate = pair_fixture(58,60)
        plan_instrumental_techniques_v2(project)
        verify_picking(guitar,snap,gate,c)
        for kind in ('duplicate_attack','false_span','wrong_note_duration','forged_stop','forged_one_tick_action'):
            with self.subTest(kind=kind):
                bad = deepcopy(guitar)
                action = bad['default_pattern_actions'][0]
                attack = next(e for e in bad['attack_events'] if e['id'] == action['id'])
                note = next(n for n in bad['notes'] if n['id'] == action['note_ids'][0])
                if kind == 'duplicate_attack':
                    bad['attack_events'].append(dict(attack))
                elif kind == 'false_span':
                    action['action_span_ticks'] += 60
                    attack.update(action_span_ticks=action['action_span_ticks'],right_hand_duration_ticks=action['action_span_ticks'])
                    note['right_hand_duration_ticks'] = action['action_span_ticks']
                elif kind == 'wrong_note_duration':
                    note['right_hand_duration_ticks'] += 60
                else:
                    from default_guitar_song_plan_v27 import rebuild_picking_actions
                    note['picking_stop_tick'] = note['start_tick']+1
                    if kind == 'forged_one_tick_action':
                        note['end_tick'] = note['picking_stop_tick']
                    rebuild_picking_actions(bad)
                with self.assertRaises(ValueError):
                    verify_picking(bad,snap,gate,c)

    def finish(self, c, project, guitar, snap, gate):
        techniques = plan_instrumental_techniques_v2(project)
        verify_picking(guitar, snap, gate, c)
        self.assertTrue(validate_finger_continuity(guitar, c.project)['valid'])
        self.assertTrue(validate_effective_bindings(guitar)['valid'])
        return techniques

    def test_joint_choice_of_string_fret_and_fingers(self):
        # A capo on fret 1 makes the requested sounding pitches match these TAB frets.
        for a,b,glide,kind,location in ((55,53,.06,'pull_off',(4,4,2)), (58,60,.06,'hammer_on',(3,2,4)),
                                        (58,60,.73,'slide',(3,2,4)), (46,48,.06,'hammer_on',(5,0,2))):
            with self.subTest(kind=kind, pitches=(a,b)):
                c, project, guitar, snap, gate = pair_fixture(a,b,glide=glide)
                t, = self.finish(c,project,guitar,snap,gate)
                self.assertEqual((t['kind'],t['string'],t['from_fret'],t['to_fret']),(kind,*location))
                i,j = t['from_finger'],t['to_finger']
                self.assertTrue({'pull_off':i>j,'hammer_on':i<j,'slide':i==j}[kind])
                if location[1] == 0:
                    self.assertEqual(i,0)
                self.assertIn(t['target_tick'], fine_picking_ticks(guitar))
                self.assertFalse(any(e['start_tick']==t['target_tick'] for e in guitar['default_pattern_actions']))
                first = next(e for e in guitar['default_pattern_actions'] if e['start_tick']==t['start_tick'])
                later = min(e['start_tick'] for e in guitar['default_pattern_actions'] if e['start_tick']>t['target_tick'])
                self.assertEqual(first['start_tick']+first['action_span_ticks'],later)

    def test_hammer_and_open_bass_at_the_same_60_tick_position(self):
        c, project, guitar, snap, gate = pair_fixture(58,60,bass=True)
        t, = self.finish(c,project,guitar,snap,gate)
        tick = t['target_tick']
        self.assertEqual(tick,540)
        pair = {n['pitch_midi']: n for n in guitar['notes'] if n['start_tick']==tick}
        self.assertEqual(set(pair),{46,60})
        self.assertEqual((pair[46]['string'],pair[46]['fret']),(5,0))
        action, = [e for e in guitar['default_pattern_actions'] if e['start_tick']==tick]
        self.assertEqual((action['kind'],action['strings'],action['note_ids']),('pluck',[5],[pair[46]['id']]))
        for table in ('default_pattern_actions','attack_events','selected_pattern_actions'):
            with self.subTest(table=table):
                edited = deepcopy(guitar)
                if table == 'selected_pattern_actions':
                    edited[table] = [dict(action,id='selected')]
                event = next(e for e in edited[table] if e['start_tick']==tick)
                event.update(kind='pinch', strings=[5,3], note_ids=[pair[46]['id'],t['to_note_id']])
                with self.assertRaisesRegex(ValueError,'左手连音目标'):
                    validate_effective_bindings(edited)
        duplicate = deepcopy(guitar)
        duplicate['instrumental_techniques'].append(dict(t,id='duplicate'))
        with self.assertRaisesRegex(ValueError,'多个来源'):
            validate_effective_bindings(duplicate)

    def test_capo_open_string_glides_render_as_hammer_on_and_pull_off(self):
        for left, right, frets, kind in ((46, 48, (0, 2), 'hammer_on'), (48, 46, (2, 0), 'pull_off')):
            with self.subTest(kind=kind):
                c, project, guitar, snapshot, gate = pair_fixture(left, right, glide=1.)
                edge, = snapshot['plan']['legato_candidates']
                self.assertEqual(edge['kind'], 'slide')
                technique, = plan_instrumental_techniques_v2(project)
                self.assertEqual((technique['string'], technique['from_fret'], technique['to_fret']), (5, *frets))
                self.assertEqual((technique['kind'], technique['source_legato_ref']), (kind, edge['id']))
                self.assertFalse(any(technique['to_note_id'] in a['note_ids'] for a in guitar['attack_events']))
                verify_picking(guitar, snapshot, gate, c)

        c, project, guitar, snapshot, gate = pair_fixture(60, 58, glide=.94)
        technique, = plan_instrumental_techniques_v2(project)
        self.assertGreater(min(technique['from_fret'], technique['to_fret']), 0)
        self.assertEqual(technique['kind'], 'slide')
        technique['kind'] = 'pull_off'
        with self.assertRaises(ValueError):
            verify_picking(guitar, snapshot, gate, c)

    def test_finger_conflict_falls_back_to_a_bound_pluck_or_pinch(self):
        c, project, guitar, snap, gate = pair_fixture(58,60,bass=True)
        target = next(n for n in guitar['notes'] if 'pending_legato' in n)
        first = next(n for n in guitar['notes'] if n['id']==target['pending_legato']['from_note_id'])
        target['finger'] = first['finger']
        self.assertEqual(self.finish(c,project,guitar,snap,gate),[])
        action = next(e for e in guitar['default_pattern_actions'] if e['id']==target['default_action_id'])
        self.assertEqual(action['kind'],'pinch')
        self.assertIn(target['id'],action['note_ids'])
        self.assertNotIn('articulation_origin',target)

    def test_held_chord_finger_allows_a_short_glide_to_land_as_hammer_or_pull(self):
        from default_guitar_song_plan_v27 import allowed_legato_kinds
        from guitar_finger_continuity import can_apply_technique

        for left, right, fingers, kind in ((58, 60, (1, 4), 'hammer_on'), (60, 58, (4, 1), 'pull_off')):
            with self.subTest(kind=kind):
                c, project, guitar, snapshot, gate = pair_fixture(left, right, glide=.94)
                held = dict(id='retained-chord', string=2, fret=3, finger=3, pitch_midi=63,
                            start_tick=420, end_tick=720, source='manual', role='harmony')
                guitar['notes'].append(held)
                guitar['locked_note_ids'] = [held['id']]
                solve_default_fingers(guitar, c.project)
                a, b = [n for n in guitar['notes'] if n.get('source_picking_ref') in (0, 1)]
                self.assertEqual((a['string'], b['string'], a['fret'], b['fret']), (3, 3, left-56, right-56))
                self.assertEqual((a['finger'], b['finger'], held['finger']), (*fingers, 3))
                timeline = validate_finger_continuity(guitar, c.project, techniques=[])['timeline']
                self.assertFalse(can_apply_technique(timeline, a, b, 'slide', clock=c))
                self.assertTrue(can_apply_technique(timeline, a, b, kind, clock=c))
                edge, = snapshot['plan']['legato_candidates']
                self.assertEqual(edge['kind'], 'slide')
                technique, = plan_instrumental_techniques_v2(project)
                self.assertEqual((technique['kind'], technique['source_legato_ref']), (kind, edge['id']))
                self.assertFalse(any(b['id'] in e['note_ids'] for e in guitar['attack_events']))
                verify_picking(guitar, snapshot, gate, c)
                forged = deepcopy(guitar)
                forged['instrumental_techniques'][0]['kind'] = 'slide'
                with self.assertRaisesRegex(ValueError, '实际连续指法'):
                    verify_picking(forged, snapshot, gate, c)
                saved_evidence = edge['evidence'].copy()
                del edge['evidence']['pluck_transient_ratio']
                with self.assertRaisesRegex(ValueError, '声学技巧绑定'):
                    verify_picking(guitar, snapshot, gate, c)
                edge['evidence'] = saved_evidence

                edge['evidence']['pluck_transient_ratio'] = .41
                with self.assertRaisesRegex(ValueError, '声学技巧绑定'):
                    verify_picking(guitar, snapshot, gate, c)
                self.assertEqual(plan_instrumental_techniques_v2(project), [])
                self.assertTrue(any(b['id'] in e['note_ids'] for e in guitar['attack_events']))
                verify_picking(guitar, snapshot, gate, c)
        self.assertEqual(allowed_legato_kinds('slide', 2, 6), ('slide',))
        self.assertEqual(allowed_legato_kinds('slide', 2, 4, legacy=True), ('slide',))

    def test_copied_slide_inherits_the_donor_pluck_ratio(self):
        from default_guitar_song_plan_v27 import legato_kinds_for_edge

        _, _, _, _, snapshot, _ = copied_phrase(glide=.94, ratio=.41)
        by_method = {t['evidence']['method']:t for t in snapshot['plan']['legato_candidates']}
        direct, moved = by_method['pair_probe'], by_method['phrase_copy']
        self.assertEqual((direct['kind'], moved['kind']), ('slide', 'slide'))
        self.assertEqual(moved['evidence']['method'], 'phrase_copy')
        self.assertEqual(moved['evidence']['pluck_transient_ratio'], direct['evidence']['pluck_transient_ratio'])
        self.assertEqual(legato_kinds_for_edge(moved, 2, 4), ('slide',))
        for bad in (None, float('nan'), -.01, '0.02'):
            with self.subTest(ratio=bad):
                edge = dict(moved, evidence=dict(moved['evidence'], pluck_transient_ratio=bad))
                self.assertEqual(legato_kinds_for_edge(edge, 2, 4), ('slide',))
                self.assertEqual(legato_kinds_for_edge(edge, 0, 2), ())

    def test_cross_bar_candidate_stays_a_pluck_on_replanning(self):
        from default_guitar_song_plan_v27 import rebuild_picking_actions

        c = clock_at(.90, 3)
        before = observation(c, 0, BAR-120, 58, 120)
        after = observation(c, 1, BAR, 60, 120)
        rows = [observation(c, 2, BAR-360, 55, 110), before, after, observation(c, 3, BAR+360, 51, 110)]
        project, guitar, snapshot, gate = arrangement(c, {}, rows, probes=[probe(before, after)])
        edge, = snapshot['plan']['legato_candidates']
        a, b = [n for n in guitar['notes'] if n.get('source_picking_ref') in (0, 1)]
        a.update(string=3, fret=2, finger=1)
        b.update(string=3, fret=4, finger=4,
                 pending_legato=dict(ref=edge['id'], from_note_id=a['id'], kind='hammer_on'))
        self.assertEqual((a['picking_measure'], b['picking_measure'], edge['measure']), (1, 2, 2))
        self.assertEqual(plan_instrumental_techniques_v2(project), [])
        self.assertTrue(any(b['id'] in e['note_ids'] for e in guitar['attack_events']))
        verify_picking(guitar, snapshot, gate, c)

        t = dict(id='forged', kind='hammer_on', from_note_id=a['id'], to_note_id=b['id'],
                 source_legato_ref=edge['id'], measure=2, right_hand_reattack=False)
        b.update(articulation_origin='left_hand_legato', articulation_ref=t['id'])
        guitar['instrumental_techniques'] = [t]
        rebuild_picking_actions(guitar)
        with self.assertRaisesRegex(ValueError, '声学技巧绑定'):
            verify_picking(guitar, snapshot, gate, c)

    def test_masked_bar_copies_a_real_legato_with_independent_provenance(self):
        c, tick, project, guitar, snap, gate = copied_phrase()
        accepted = self.finish(c,project,guitar,snap,gate)
        n, = [n for n in guitar['notes'] if n['start_tick']==tick]
        self.assertNotIn('source_picking_ref',n)
        self.assertEqual(n['source_recovery_ref'],f'rec_3_540_{n["pitch_midi"]}')
        self.assertIn(tick,fine_picking_ticks(guitar))
        self.assertTrue(any(t['to_note_id']==n['id'] and t['kind']=='hammer_on' for t in accepted))
        forged = deepcopy(guitar)
        next(n for n in forged['notes'] if n['start_tick']==tick)['source_picking_ref'] = 0
        with self.assertRaisesRegex(ValueError,'恢复记录'):
            verify_picking(forged,snap,gate,c)

    def test_early_barline_attack_keeps_the_shared_tick_and_raw_gate(self):
        c = clock_at(1.44,3)
        shared = dict(harmony_windows=[window(0,BAR,selected=dict(root_pc=2,bass_pc=2)),
                                       window(BAR,2*BAR,selected=dict(root_pc=0,bass_pc=7))])
        rows = [observation(c,i,t,p,155) for i,(t,p) in enumerate(((1680,50),(1915,43),(2160,55),(2400,60)))]
        project,guitar,snap,gate = arrangement(c,shared,rows,capo=0)
        early = next(n for n in guitar['notes'] if n.get('source_picking_ref')==1)
        self.assertEqual((early['start_tick'],early['picking_measure']),(BAR,2))
        self.assertEqual(snap['plan']['bar_alignments'][0]['source_start_us'],rows[1]['start_us'])
        self.finish(c,project,guitar,snap,gate)
        closed = dict(gate,source_rest_intervals=[window(BAR-15,BAR,c)])
        with self.assertRaisesRegex(ValueError,'最终门控'):
            verify_picking(guitar,snap,closed,c)

    def test_dense_music_uses_a_wider_row_then_preserves_bass_and_technique(self):
        c = clock_at(.90,3)
        rows = [observation(c,i,t,(56,58,60)[i%3],56) for i,t in enumerate(range(0,1440,60))]
        rows[0] = observation(c,0,0,46,56)
        project,guitar,snap,gate = arrangement(c,{},rows,probes=[probe(rows[1],rows[2])])
        self.assertGreater(len(guitar['notes']),16)
        self.assertFalse(guitar['default_right_hand_plan']['picking_spacing_omissions'])
        ranked = list(_sources(snap,guitar,gate,c,(),(),()))
        c.project['events'] = [dict(start_tick=t,lyric=dict(text='轻轻弹起')) for t in range(0,960,120)]
        remaining,omitted = _fit_legacy_spacing(guitar['notes'],ranked,project,())
        self.assertTrue(omitted)
        protected = {i for n in guitar['notes'] if 'pending_legato' in n
                     for i in (n['id'],n['pending_legato']['from_note_id'])}
        self.assertTrue(protected)
        self.assertTrue(protected <= {n['id'] for n in remaining})
        self.assertTrue(any(n['start_tick']==0 and n['role']=='bass' for n in remaining))


class Outputs(TestCase):
    def test_manual_selection_rebinds_all_durations_and_removes_superseded_fingers(self):
        from guitar_pattern_selection import assess_selection, catalogue, compile_selection

        c = clock_at(.90,3)
        rows = [observation(c,0,BAR-480,55,160),observation(c,1,BAR+240,52,230),
                observation(c,2,BAR+720,48,160),observation(c,3,2*BAR+480,55,180)]
        project,guitar,snap,gate = arrangement(c,{},rows,capo=0)
        plan_instrumental_techniques_v2(project)
        guitar['configuration']['maximum_fret'] = 12
        old = next(n for n in guitar['notes'] if n['start_tick']<BAR)
        old.update(section='vocal',role='harmony')
        take = next(n for n in guitar['notes'] if n['start_tick']==BAR+240)
        take.update(section='vocal',role='bass')
        # The next measure begins during a 720-tick original action.
        e = next(e for e in guitar['default_pattern_actions'] if old['id'] in e['note_ids'])
        e['action_span_ticks'] = 720
        old['right_hand_duration_ticks'] = 720
        old['picking_stop_tick'] = BAR + 240
        guitar['finger_barres'] = [dict(start_tick=BAR+60,end_tick=BAR+400,derived=True,
                                      finger=1,fret=4,low_string=6,high_string=2)]
        guitar['default_right_hand_plan']['supplemental_fingers'] = {take['id']:take['finger']}
        guitar['readable_harmony'] = [dict(id='C',name='C',key='C',root_pc=0,bass_pc=0,quality='',
                                           start_tick=0,end_tick=3*BAR,pitch_classes=[0,4,7])]
        project['printed_default_source'] = dict(binding_version=1,eligible=[2],printed=[1,2,3])
        pattern = next(row for row in catalogue()['patterns'] if row['uniform'] and len(row['events'])==4)
        selection = dict(ranges=[dict(start_measure=2,end_measure=2,choice=dict(pattern_id=pattern['id']))])
        revised,_ = compile_selection(project,selection)
        result = revised['arrangements']['guitar']
        self.assertNotIn(guitar['finger_barres'][0],result['finger_barres'])
        self.assertNotIn(take['id'],result['default_right_hand_plan']['supplemental_fingers'])
        attacks = {e['id']:e for e in result['attack_events']}
        self.assertEqual(next(e for e in result['default_pattern_actions'] if old['id'] in e['note_ids'])
                         ['action_span_ticks'],480)
        for e in result['default_pattern_actions'] + result['selected_pattern_actions']:
            self.assertEqual(attacks[e['id']]['right_hand_duration_ticks'],e['action_span_ticks'])
            for n in result['notes']:
                if n['id'] in e['note_ids']:
                    self.assertEqual(n['right_hand_duration_ticks'],e['action_span_ticks'])
        check = assess_selection(revised,project)
        self.assertTrue(check['valid'],check)

    def test_boundary_technique_target_can_be_rebound_to_a_pluck_after_manual_selection(self):
        from default_guitar_song_plan_v27 import rebuild_picking_actions
        from guitar_pattern_selection import assess_selection, catalogue, compile_selection

        c = clock_at(.90,3)
        rows = [observation(c,0,BAR-120,55,119),observation(c,1,BAR,57,210),
                observation(c,2,BAR+480,48,150),observation(c,3,2*BAR+480,55,150)]
        project,guitar,snap,gate = arrangement(c,{},rows,capo=0)
        plan_instrumental_techniques_v2(project)
        guitar['configuration']['maximum_fret'] = 12
        a = next(n for n in guitar['notes'] if n.get('source_picking_ref')==0)
        b = next(n for n in guitar['notes'] if n.get('source_picking_ref')==1)
        a.update(string=3,fret=0,finger=0,section='vocal',role='harmony',end_tick=BAR)
        b.update(string=3,fret=2,finger=1,articulation_origin='left_hand_legato',articulation_ref='cross-edge')
        guitar['instrumental_techniques'] = [dict(id='cross-edge',kind='hammer_on',from_note_id=a['id'],to_note_id=b['id'],
                                               string=3,from_fret=0,to_fret=2,from_finger=0,to_finger=1,
                                               start_tick=a['start_tick'],target_tick=BAR,measure=2,right_hand_reattack=False)]
        rebuild_picking_actions(guitar)
        guitar['readable_harmony'] = [dict(id='C',name='C',key='C',root_pc=0,bass_pc=0,quality='',
                                           start_tick=0,end_tick=3*BAR,pitch_classes=[0,4,7])]
        project['printed_default_source'] = dict(binding_version=1,eligible=[1],printed=[1,2,3])
        pattern = next(row for row in catalogue()['patterns'] if row['uniform'] and len(row['events'])==4)
        selection = dict(ranges=[dict(start_measure=1,end_measure=1,choice=dict(pattern_id=pattern['id']))])
        revised,_ = compile_selection(project,selection)
        result = revised['arrangements']['guitar']
        target = next(n for n in result['notes'] if n['id']==b['id'])
        self.assertFalse(result['instrumental_techniques'])
        self.assertIn('default_action_id',target)
        self.assertNotIn('articulation_ref',target)
        check = assess_selection(revised,project)
        self.assertTrue(check['valid'],check)

    def test_musicxml_recovers_cross_bar_ties_and_rejects_changed_technique_endpoints(self):
        c,project,guitar,snap,gate = pair_fixture(58,60)
        technique, = plan_instrumental_techniques_v2(project)
        bars = c.project['timing']['measure_timeline']
        c.project['events'] = [dict(id=f"rest-{b['number']}",measure=b['number'],start_tick=b['start_tick'],
                                    end_tick=b['end_tick'],pitch_midi=None,type='whole',dots=0,
                                    grace=False,kind='rest',duration_ticks=BAR,ties=[]) for b in bars]
        guitar['notes'].append(dict(id='across', start_tick=BAR-120,end_tick=BAR+120,pitch_midi=41,
                                    string=6,fret=0,role='bass',velocity=70,finger=0,hand_position=1))
        xml = build_xml(project,'guitar')
        notes, result = parse_musicxml_notes(xml)
        self.assertTrue(result['valid'],result['errors'])
        self.assertEqual((notes['across']['start_tick'],notes['across']['end_tick']),(BAR-120,BAR+120))
        self.assertTrue(validate_xml_techniques(xml,guitar)['valid'])
        for field,value in (('notations/technical/string','6'),('notations/technical/fret','17'),
                            ('pitch/octave','7'),('duration','1')):
            with self.subTest(field=field):
                bad = deepcopy(xml)
                node = next(n for n in bad.findall('part/measure/note')
                            if technique['to_note_id']+'_fragment_' in n.get('id',''))
                node.find(field).text = value
                self.assertFalse(validate_xml_techniques(bad,guitar)['valid'])

    def test_musicxml_pickup_capo_and_ties_preserve_hammer_pull_and_slide(self):
        from accompaniment_analysis import SongClock
        from export_timing_revision import inspect_xml

        voice = clock_at(.90, 4).project
        bars = voice['timing']['measure_timeline']
        bars[0].update(end_tick=480, end_seconds=.90, pickup=True)
        for bar in bars[1:]:
            bar['start_tick'] -= BAR - 480
            bar['end_tick'] -= BAR - 480
            bar['start_seconds'] = .9 * bar['start_tick'] / 480
            bar['end_seconds'] = .9 * bar['end_tick'] / 480
        voice['statistics']['total_ticks'] = bars[-1]['end_tick']
        voice['timing']['initial_pickup_measure'] = True
        c = SongClock(voice)
        voice['events'] = [
            dict(id=f"rest-{bar['number']}", measure=bar['number'], start_tick=bar['start_tick'],
                 end_tick=bar['end_tick'], pitch_midi=None, type='quarter' if bar['pickup'] else 'whole',
                 dots=0, grace=False, kind='rest', duration_ticks=bar['end_tick']-bar['start_tick'], ties=[])
            for bar in bars
        ]
        rows, probes = [], []
        for bar, (p, q, glide) in zip(bars[1:], ((58, 60, .06), (55, 53, .06), (60, 58, .82))):
            start = bar['start_tick']
            left = observation(c, len(rows), start + 420, p, 112)
            right = observation(c, len(rows)+1, start + 540, q, 115)
            rows.extend([left, right, observation(c, len(rows)+2, start + 480, 46, 160),
                         observation(c, len(rows)+3, start + 900, 51, 110),
                         observation(c, len(rows)+4, start + 1140, 57, 110)])
            probes.append(probe(left, right, glide=glide))
        project, guitar, _, _ = arrangement(c, {}, rows, probes=probes)
        techniques = plan_instrumental_techniques_v2(project)
        self.assertEqual({e['kind'] for e in techniques}, {'hammer_on', 'pull_off', 'slide'})
        guitar['notes'].append(dict(id='pickup_sustain', start_tick=360, end_tick=600, pitch_midi=41,
                                    string=6, fret=0, role='bass', velocity=70, finger=0, hand_position=1))

        xml = ET.fromstring(ET.tostring(build_xml(project, 'guitar')))
        first = xml.find('part/measure')
        self.assertEqual((first.get('number'), first.get('implicit')), ('0', 'yes'))
        self.assertEqual(first.findtext('attributes/staff-details/capo'), '1')
        self.assertEqual(validate_xml_techniques(xml, guitar), dict(valid=True, techniques=3))
        inspection = inspect_xml(xml, bars, 'guitar')
        self.assertTrue(inspection['valid'], inspection['errors'])
        self.assertEqual([r['actual_ticks'] for r in inspection['measure_durations']], [480, BAR, BAR, BAR])
        notes, parsed = parse_musicxml_notes(xml)
        self.assertTrue(parsed['valid'], parsed['errors'])
        self.assertEqual((notes['pickup_sustain']['start_tick'], notes['pickup_sustain']['end_tick']), (360, 600))
        for mark in ('hammer-on', 'pull-off', 'slide'):
            self.assertEqual([m.get('type') for m in xml.findall(f'.//{mark}')], ['start', 'stop'])

    def test_svg_technique_uses_parent_and_child_transforms_and_checks_the_viewport(self):
        c,project,guitar,snap,gate = pair_fixture(58,60)
        technique, = plan_instrumental_techniques_v2(project)
        bars = c.project['timing']['measure_timeline']
        c.project['events'] = [dict(id=f"r{b['number']}",measure=b['number'],start_tick=b['start_tick'],
                                    pitch_midi=None,type='whole',dots=0,grace=False,kind='rest',duration_ticks=BAR,
                                    end_tick=b['end_tick'],ties=[]) for b in bars]
        root = ET.fromstring(render_row(project,bars,guitar=True))
        group = next(g for g in root.iter() if g.get('data-technique-id'))
        group.set('transform','translate(11, 0)')
        for child in group:
            child.set('transform','translate(-11 0)')
        self.assertEqual(read_visible_techniques(root,guitar),([technique['id']],[]))
        group[1].set('transform','translate(1 0)')
        self.assertFalse(read_visible_techniques(root,guitar)[0])
        group[1].set('transform','translate(-11 0)')
        tab = next(g for g in root.iter() if g.get('data-shared-tab')=='true')
        tab.set('transform','translate(0 -2000)')
        self.assertTrue(any('可视谱面' in error for error in read_visible_techniques(root,guitar)[1]))

    def test_a4_actual_renderer_accepts_three_dense_bars_with_lyrics_and_techniques(self):
        from default_guitar_song_plan_v27 import _print_geometry, fit_final_spacing
        from measure_row_policy import RowSpaceError

        c = clock_at(.90,3)
        rows = [observation(c,i,t,(55,57,59,57)[i%4],56) for i,t in enumerate(range(0,3*BAR,60))]
        probes = [probe(rows[i],rows[i+1]) for i in (8,16,40,48,72,80)]
        project,guitar,snap,gate = arrangement(c,{},rows,probes=probes,capo=0)
        self.assertEqual(len({n['start_tick'] for n in guitar['notes']}), 96)
        techniques = plan_instrumental_techniques_v2(project)
        self.assertGreaterEqual(len(techniques),3)
        bars = c.project['timing']['measure_timeline']
        c.project['events'] = [dict(id=f'voice-{i}-{j}',measure=i+1,start_tick=i*BAR+j*480,
                                    end_tick=i*BAR+(j+1)*480,pitch_midi=60,type='quarter',dots=0,grace=False,
                                    kind='note',duration_ticks=480,ties=[],lyric=dict(text='穿过漫长夜色',character_index=i*4+j))
                               for i in range(3) for j in range(4)]

        renderer = _print_geometry()
        native = renderer.original_layers(project,bars)
        with self.assertRaises(RowSpaceError):
            renderer.html_document(project,a4_form(guitar,bars),bars,210.,'♩ = 67',native=native)
        fit_final_spacing(project,snap)
        html,*_ = renderer.html_document(project,a4_form(guitar,bars),bars,210.,'♩ = 67',native=native)
        self.assertIn('size:210.0mm 297.0mm',html)
        self.assertTrue(guitar['default_right_hand_plan']['picking_spacing_omissions'])
        self.assertEqual(guitar['instrumental_techniques'],techniques)
        self.assertEqual(sum(n['start_tick']%480==0 for n in guitar['notes']),12)
        verify_picking(guitar,snap,gate,c)

    def test_a4_keeps_all_sixteen_fingerpicking_columns_under_english_lyrics(self):
        from default_guitar_song_plan_v27 import _print_geometry, fit_final_spacing

        c = clock_at(.90, 3)
        words = (('A', 'bed', 'ne', 'go'), ('mount', 'ain', 'worthy', 'higher'),
                 ('Halle', 'lujah', 'forever', 'beautiful'))
        c.project['events'] = [
            dict(id=f'english-{i}-{j}', measure=i+1, start_tick=i*BAR+j*480, end_tick=i*BAR+(j+1)*480,
                 pitch_midi=60, type='quarter', dots=0, grace=False, kind='note', duration_ticks=480, ties=[],
                 lyric=dict(text=part, character_index=4*i+j))
            for i, parts in enumerate(words) for j, part in enumerate(parts)
        ]
        rows = [observation(c, 16*i+j, i*BAR+60*j, (46, 55, 57, 59)[j % 4], 56)
                for i in range(3) for j in range(16)]
        project, guitar, snap, gate = arrangement(c, {}, rows, capo=0)
        plan_instrumental_techniques_v2(project)
        with patch('guitar_finger_continuity.validate_finger_continuity', wraps=validate_finger_continuity) as validate:
            fit_final_spacing(project, snap)
        validate.assert_not_called()
        self.assertEqual({n['start_tick'] for n in guitar['notes']}, {r['start_tick'] for r in rows})
        self.assertFalse(guitar['default_right_hand_plan'].get('picking_spacing_omissions'))
        bars = c.project['timing']['measure_timeline']
        html,*_ = _print_geometry().html_document(project, a4_form(guitar, bars), bars, 210., '♩ = 67')
        self.assertIn('size:210.0mm 297.0mm', html)
        self.assertIn('beautiful', html)
        verify_picking(guitar, snap, gate, c)

    def test_a4_overflow_is_checked_even_with_sixteen_columns_per_bar(self):
        from default_guitar_song_plan_v27 import _print_geometry, fit_final_spacing, rebuild_picking_actions
        from measure_row_policy import RowSpaceError

        c = clock_at(.90, 3)
        bars = c.project['timing']['measure_timeline']
        rows = [observation(c, 16*i+j, i*BAR+60*j, 73+2*(j % 2), 56)
                for i in range(3) for j in range(16)]
        project, guitar, snap, gate = arrangement(c, {}, rows, capo=0)
        plan_instrumental_techniques_v2(project)
        c.project['events'] = [dict(id=f"rest-{b['number']}", measure=b['number'], start_tick=b['start_tick'],
                                    end_tick=b['end_tick'], pitch_midi=None, type='whole', dots=0, grace=False,
                                    kind='rest', duration_ticks=BAR, ties=[]) for b in bars]
        by_tick = {n['start_tick']: dict(n) for n in guitar['notes']}
        self.assertEqual(set(by_tick), {r['start_tick'] for r in rows})
        engine = _print_geometry()
        native = engine.original_layers(project, bars)
        with self.assertRaises(RowSpaceError):
            engine.html_document(project, a4_form(guitar, bars), bars, 210., '', native=native)
        fit_final_spacing(project, snap)
        engine.html_document(project, a4_form(guitar, bars), bars, 210., '', native=native)
        omissions = guitar['default_right_hand_plan']['picking_spacing_omissions']
        self.assertTrue(omissions)
        self.assertEqual({r['start_tick'] for r in omissions}, set(by_tick) - {n['start_tick'] for n in guitar['notes']})
        self.assertTrue(all(r['start_tick'] % 480 for r in omissions))
        verify_picking(guitar, snap, gate, c)

        for row in omissions:
            t = row['start_tick']
            restored = deepcopy(guitar)
            restored['notes'].append(by_tick[t])
            rebuild_picking_actions(restored)
            edition = dict(project, arrangements=dict(project['arrangements'], guitar=restored))
            with self.assertRaises(RowSpaceError):
                engine.html_document(edition, a4_form(restored, bars), bars, 210., '', native=native)

    def test_a4_spacing_uses_one_full_render_for_a_43_bar_score(self):
        import default_guitar_song_plan_v27 as planner
        from measure_row_policy import RowSpaceError

        c = clock_at(.90, 43)
        bars = c.project['timing']['measure_timeline']
        dense = {0, 1, 2}
        ticks = [i*BAR+t for i in range(43) for t in (range(0, 960, 60) if i in dense else range(0, BAR, 480))]
        rows = [observation(c, i, t, (74 + i % 2) if t // BAR in dense else (55, 57, 59, 57)[i % 4], 56)
                for i, t in enumerate(ticks)]
        project, guitar, snapshot, gate = arrangement(c, {}, rows, capo=0)
        plan_instrumental_techniques_v2(project)
        c.project['events'] = [
            dict(id=f'lyric-{i}-{j}', measure=i+1, start_tick=i*BAR+j*480, end_tick=i*BAR+(j+1)*480,
                 pitch_midi=60, type='quarter', dots=0, grace=False, kind='note', duration_ticks=480, ties=[],
                 lyric=dict(text=word, character_index=i*4+j))
            for i in range(43) for j, word in enumerate(('mount', 'ain', 'worthy', 'higher'))
        ]
        engine = planner._print_geometry()
        native = engine.original_layers(project, bars)
        with self.assertRaises(RowSpaceError):
            engine.html_document(project, a4_form(guitar, bars), bars, 210., '', native=native)
        printer = planner._spacing_printer
        native_renderer = engine.html_document
        finished = []

        def capture(*args, **kwargs):
            result = native_renderer(*args, **kwargs)
            finished.append((args, kwargs, result))
            return result

        def capture_renderer(performance, source):
            result = printer(performance, source)
            self.enterContext(patch.object(performance, 'html_document', side_effect=capture))
            return result

        with (patch.object(engine, 'row_svg', wraps=engine.row_svg) as draw_row,
              patch.object(planner, '_spacing_printer', side_effect=capture_renderer)):
            start = perf_counter()
            planner.fit_final_spacing(project, snapshot)
            elapsed = perf_counter()-start
        omissions = guitar['default_right_hand_plan']['picking_spacing_omissions']
        self.assertTrue(omissions)
        self.assertTrue(all(r['measure']-1 in dense and r['start_tick'] % 480 for r in omissions))
        print(f'A4 spacing: 43 bars, {len(omissions)} omitted columns, {elapsed:.3f} s', flush=True)
        self.assertLess(elapsed, 1.)
        args, kwargs, result = finished[0]
        self.assertEqual(len(finished), 1)
        self.assertEqual(draw_row.call_count, result[0].count('class="score-staff"'))
        self.assertEqual(native_renderer(*args, **kwargs), result)
        verify_picking(guitar, snapshot, gate, c)

    def test_a4_spacing_preserves_the_slide_by_omitting_another_column(self):
        from default_guitar_song_plan_v27 import _print_geometry, fit_final_spacing
        from measure_row_policy import RowSpaceError

        c, project, guitar, snapshot, gate = a4_slide_fixture()
        bars = c.project['timing']['measure_timeline']
        slide, = guitar['instrumental_techniques']
        self.assertEqual((slide['kind'], slide['string'], slide['start_tick'], slide['target_tick']),
                         ('slide', 5, 540, 600))
        before = validate_finger_continuity(guitar, c.project)
        self.assertTrue(before['valid'])
        self.assertNotIn(1, next(f for f in before['timeline'] if f['start_tick'] == 540)['fingers'])
        trial = dict(guitar, notes=[n for n in guitar['notes'] if n['start_tick'] != 360])
        after = validate_finger_continuity(trial, c.project)
        self.assertEqual(next(f for f in after['timeline'] if f['start_tick'] == 540)['fingers'][1], (2, 1, 3))
        self.assertEqual(after['errors'], ['slide 指法或跨度不成立 source_pick_540_5 → source_pick_600_5'])
        engine = _print_geometry()
        with self.assertRaises(RowSpaceError):
            engine.html_document(project, a4_form(guitar, bars), bars, 210., '')

        fit_final_spacing(project, snapshot)

        omissions = guitar['default_right_hand_plan']['picking_spacing_omissions']
        self.assertNotIn(360, {r['start_tick'] for r in omissions})
        self.assertTrue(any(r['measure'] == 1 for r in omissions))
        self.assertEqual(guitar['instrumental_techniques'], [slide])
        self.assertTrue(validate_finger_continuity(guitar, c.project)['valid'])
        verify_picking(guitar, snapshot, gate, c)
        engine.html_document(project, a4_form(guitar, bars), bars, 210., '')

    def test_a4_spacing_replans_to_a_pluck_when_only_the_overlapping_column_fits(self):
        from default_guitar_song_plan_v27 import _print_geometry, fit_final_spacing

        c, project, guitar, snapshot, gate = a4_slide_fixture()
        bars = c.project['timing']['measure_timeline']
        slide, = guitar['instrumental_techniques']
        endpoints = {slide['from_note_id'], slide['to_note_id']}
        for n in guitar['notes']:
            if n['id'] not in endpoints and n['start_tick'] not in (360, BAR+60, 2*BAR+60):
                n['reviewed'] = True
        with patch('instrumental_techniques.plan_instrumental_techniques_v2',
                   wraps=plan_instrumental_techniques_v2) as replan:
            fit_final_spacing(project, snapshot)
        replan.assert_called_once()
        self.assertIn(360, {r['start_tick'] for r in guitar['default_right_hand_plan']['picking_spacing_omissions']})
        self.assertFalse(guitar['instrumental_techniques'])
        self.assertTrue(any(e['note_ids'] == ['source_pick_600_5'] for e in guitar['attack_events']))
        self.assertTrue(validate_finger_continuity(guitar, c.project)['valid'])
        verify_picking(guitar, snapshot, gate, c)
        _print_geometry().html_document(project, a4_form(guitar, bars), bars, 210., '')

    def test_a4_spacing_rejects_a_new_barre_conflict_without_any_technique(self):
        from default_guitar_song_plan_v27 import fit_final_spacing, rebuild_picking_actions

        c, project, guitar, snapshot, gate = a4_slide_fixture()
        guitar['instrumental_techniques'] = []
        for n in guitar['notes']:
            n.pop('articulation_origin', None)
            n.pop('articulation_ref', None)
            if n['id'] == 'source_pick_540_5':
                n['finger'] = 1
        rebuild_picking_actions(guitar)
        self.assertTrue(validate_finger_continuity(guitar, c.project)['valid'])
        trial = dict(guitar, notes=[n for n in guitar['notes'] if n['start_tick'] != 360])
        self.assertEqual(validate_finger_continuity(trial, c.project)['errors'], ['同指占用、指号或横按冲突 540'])

        fit_final_spacing(project, snapshot)

        omissions = guitar['default_right_hand_plan']['picking_spacing_omissions']
        self.assertTrue(any(r['measure'] == 1 for r in omissions))
        self.assertNotIn(360, {r['start_tick'] for r in omissions})
        self.assertTrue(validate_finger_continuity(guitar, c.project)['valid'])
        verify_picking(guitar, snapshot, gate, c)

    def test_a4_spacing_keeps_reviewed_manual_and_sustained_selection_columns(self):
        from default_guitar_song_plan_v27 import fit_final_spacing

        c = clock_at(.90, 3)
        bars = c.project['timing']['measure_timeline']
        rows = [observation(c, 16*i+j, i*BAR+60*j, 73+2*(j % 2), 56)
                for i in range(3) for j in range(16)]
        project, guitar, snap, _ = arrangement(c, {}, rows, capo=0)
        plan_instrumental_techniques_v2(project)
        c.project['events'] = [dict(id=f"rest-{b['number']}", measure=b['number'], start_tick=b['start_tick'],
                                    end_tick=b['end_tick'], pitch_midi=None, type='whole', dots=0, grace=False,
                                    kind='rest', duration_ticks=BAR, ties=[]) for b in bars]
        reference = deepcopy(project)
        fit_final_spacing(reference, snap)
        tick = reference['arrangements']['guitar']['default_right_hand_plan']['picking_spacing_omissions'][0]['start_tick']
        for protection in ('locked', 'reviewed', 'selection', 'held'):
            with self.subTest(protection=protection):
                current = deepcopy(project)
                g = current['arrangements']['guitar']
                note = next(n for n in g['notes'] if n['start_tick'] == tick)
                if protection == 'locked':
                    g['locked_note_ids'] = [note['id']]
                elif protection == 'reviewed':
                    note['reviewed'] = True
                elif protection == 'selection':
                    g['notation_regions'] = [dict(start_tick=tick+20, end_tick=tick+40, reason='explicit_selection')]
                else:
                    g['selected_pattern_actions'] = [
                        dict(id='manual-hold', kind='hold', start_tick=tick-25, action_span_ticks=50, note_ids=[])]
                fit_final_spacing(current, snap)
                omitted = g['default_right_hand_plan']['picking_spacing_omissions']
                self.assertTrue(omitted)
                self.assertNotIn(tick, {r['start_tick'] for r in omitted})
                self.assertIn(note['id'], {n['id'] for n in g['notes']})

    def test_repeat_fret_hits_keep_the_second_visit_technique_tick(self):
        from score_follow_schema import assemble, song_id

        c = clock_at(.90,3)
        strokes = [(420,58),(540,60),(900,51),(1140,57)]
        rows = [observation(c,i*10+j,i*BAR+t,p,112) for i in range(2) for j,(t,p) in enumerate(strokes)]
        project,guitar,snap,gate = arrangement(c,{},rows,probes=[probe(rows[0],rows[1]),probe(rows[4],rows[5])])
        self.assertEqual(len(plan_instrumental_techniques_v2(project)),2)
        bars = c.project['timing']['measure_timeline']
        source = SimpleNamespace(clock=c,bars=bars,project=project,files={'guitar_pdf':dict(sha256='1'*64,pages=1)},
                                 song_id=song_id('反复跟谱'),timing=dict(midi={},chords=[],sections=[]))
        hits = [[t,.13 + t/BAR*.34,.4,.45,'fret'] for t,_ in strokes]
        raw = [[dict(bbox=[.07,.2,.93,.8],bars=[dict(number=1,plays=[1,2],rect=[.1,.3,.50,.7],hits=hits),
                                                dict(number=3,plays=[3],rect=[.50,.3,.90,.7],hits=[])])]]
        result = assemble(source,'guitar',[{}],raw)
        self.assertIn(540,{tick for tick,_ in result['visits'][1]['anchors']})
        self.assertEqual(result['visits'][1]['start_tick']+540,BAR+540)

    def test_printed_second_pass_uses_its_own_recovery_and_articulation_refs(self):
        c = clock_at(.90,3)
        strokes = [(420,58),(540,60),(900,51),(1140,57),(1500,53)]
        rows = [observation(c,i*10+j,i*BAR+t,p,120 if j==0 else 110) for i in range(2)
                for j,(t,p) in enumerate(strokes)]
        rows[1]['rise_db'] = rows[6]['rise_db'] = -2.
        project,guitar,snap,gate = arrangement(c,{},rows,probes=[probe(rows[0],rows[1]),probe(rows[5],rows[6])])
        self.assertEqual(len(plan_instrumental_techniques_v2(project)),2)
        bars = c.project['timing']['measure_timeline']
        actions, links = performance_layers(guitar)
        measures = [dict(start=b['start_tick'],end=b['end_tick'],printed_measure=1 if i<2 else i+1,
                         notes=[dict(at=n['start_tick']-b['start_tick']) for n in guitar['notes']
                                if b['start_tick']<=n['start_tick']<b['end_tick']])
                    for i,b in enumerate(bars)]
        printed = deepcopy(guitar)
        expanded = deepcopy(guitar['notes'])
        first_pass = {(n['start_tick'],n['string'],n['fret']):n for n in guitar['notes'] if n['start_tick']<BAR}
        for n in expanded:
            if BAR<=n['start_tick']<2*BAR:
                first = first_pass[n['start_tick']-BAR,n['string'],n['fret']]
                for key in ('source_picking_ref','source_recovery_ref','picking_measure','right_hand_duration_ticks'):
                    n.pop(key,None)
                    if key in first:
                        n[key] = first[key]
        _rebuild_bindings(printed,measures,expanded)
        self.assertEqual([r['source_legato_ref'] for r in printed['instrumental_techniques']],
                         [r['source_legato_ref'] for r in links])
        self.assertEqual({n['source_recovery_ref'] for n in printed['notes'] if 'source_recovery_ref' in n},
                         {r['id'] for r in snap['plan']['recovery_events']})
        verify_picking(printed,snap,gate,c)
        verify_guitar_projection(snap,guitar_source_actions(printed,precise=True),gate,c,guitar=printed)
        project['arrangements']['guitar'] = printed
        c.project['events'] = [dict(id=f"rest-{b['number']}",measure=b['number'],start_tick=b['start_tick'],
                                    end_tick=b['end_tick'],pitch_midi=None,type='whole',dots=0,
                                    grace=False,kind='rest',duration_ticks=BAR,ties=[]) for b in bars]
        self.assertIn('data-technique-id',render_row(project,bars,guitar=True))

    def test_piano_preserves_original_minimum_when_fine_guitar_moves_or_is_omitted(self):
        from piano_original_v38 import _release, allocate

        c = clock_at(.60,2)
        original = dict(id='piano',on_tick=480,written_end_tick=720,key_up_tick=720,pitch_midi=67,hand='right',
                        origin='piano_original',voice_role='melody',velocity=72,measure=1)
        transfer = dict(id='guitar',on_tick=540,written_end_tick=600,key_up_tick=600,pitch_midi=55,hand='right',
                        origin='guitar_picking',voice_role='transfer',velocity=60,measure=1)
        for pitch in (55, 67):
            with self.subTest(pitch=pitch):
                placed, log = allocate([original,dict(transfer,pitch_midi=pitch)],c,protect_original=True)
                _release(placed,c,protect_original=True)
                keep = next(n for n in placed if n['id']=='piano')
                self.assertGreaterEqual(keep['written_end_tick']-keep['on_tick'],120)
                self.assertEqual([n['hand'] for n in placed if n['id']=='guitar'],['left'] if pitch==55 else [])
                if pitch==67:
                    self.assertEqual(log[-1]['problem']['code'],'protect_original_key_duration')

    def test_reattributed_piano_observation_only_transfers_on_the_guitar_slot(self):
        c, shared, truth = repeated()
        target = 2*BAR+600
        wanted = next(r for r in truth if r['start_tick']==target)
        rows = [relabel(r,'piano') if r is wanted else r for r in truth]
        project,guitar,snap,gate = arrangement(c,shared,rows,truth)
        plan_instrumental_techniques_v2(project)
        source,form = piano_fixture(c,rows,actions=guitar_source_actions(guitar,precise=True),gate=gate)
        source.binding['accompaniment_policy_version'] = '3.11'
        source.accompaniment_v38 = snap
        notes,_ = material(source,form)
        transferred, = [n for n in notes if n['source_refs'] and n['source_refs'][0]==wanted['id']]
        self.assertEqual((transferred['origin'],transferred['on_tick']),('guitar_picking',target))
        self.assertTrue(verify_source_note(source,transferred))
        invented = dict(transferred,origin='piano_original',source_id=f"observation/{wanted['id']}")
        self.assertFalse(verify_source_note(source,invented))

    def test_piano_bar_quantization_requires_the_shared_early_alignment(self):
        from piano_original_v38 import extract_keys, _piano_alignments

        c = clock_at(.60,2)
        shared = dict(harmony_windows=[window(0,BAR,selected=dict(root_pc=2,bass_pc=2)),
                                       window(BAR,2*BAR,selected=dict(root_pc=0,bass_pc=0))])
        rows = [observation(c,0,BAR-10,55,250,'piano'),observation(c,1,BAR-10,54,250,'piano')]
        plan = run(c,shared,rows,rows)
        gate = dict(timeline_v38=[window(0,2*BAR,state='active')])
        keys,_ = extract_keys(rows,c,c.project['timing']['measure_timeline'],gate['timeline_v38'],{0,1},
                              precision_gate=gate,piano_alignments=_piano_alignments(plan))
        self.assertEqual({n['id']:n['tick'] for n in keys},{0:BAR,1:BAR-120})

    def test_svg_xml_and_printed_guitar_have_one_articulation_per_target(self):
        for glide, delta, tag in ((.06,2,'hammer-on'),(.06,-2,'pull-off'),(.73,2,'slide')):
            with self.subTest(tag=tag):
                c = clock_at(.90,3)
                a = observation(c,0,420,58,112)
                b = observation(c,1,540,58+delta,160)
                bass = observation(c,2,480,46,160)
                rows = [a,b,bass,observation(c,3,900,51,110),observation(c,4,1140,57,110)]
                project,guitar,snap,gate = arrangement(c,{},rows,probes=[probe(a,b,glide=glide)])
                technique, = plan_instrumental_techniques_v2(project)
                bars = c.project['timing']['measure_timeline']
                c.project['events'] = [dict(id=f"rest-{b['number']}", measure=b['number'], start_tick=b['start_tick'],
                                           end_tick=b['end_tick'], pitch_midi=None, type='whole', dots=0,
                                           grace=False, kind='rest', duration_ticks=BAR, ties=[]) for b in bars]
                svg = ET.fromstring(render_row(project,bars,guitar=True))
                self.assertEqual(read_visible_techniques(svg,guitar),([technique['id']],[]))
                xml = build_xml(project,'guitar')
                self.assertEqual(validate_xml_techniques(xml,guitar),dict(valid=True,techniques=1))
                fragments = [n for n in xml.findall('part/measure/note')
                             if technique['from_note_id']+'_fragment_' in n.get('id','')]
                self.assertGreater(len(fragments),1)
                self.assertIsNotNone(fragments[-1].find(f'.//{tag}[@type="start"]'))
                self.assertIsNone(fragments[0].find(f'.//{tag}'))
                self.assertEqual(len(xml.findall(f'.//{tag}[@type="stop"]')),1)
                self.assertTrue(parse_musicxml_notes(xml)[1]['valid'])
                actions,links = performance_layers(guitar)
                measures = [dict(start=b['start_tick'],end=b['end_tick'],printed_measure=b['number'],
                                 notes=[dict(at=n['start_tick']-b['start_tick']) for n in guitar['notes']
                                        if b['start_tick']<=n['start_tick']<b['end_tick']],
                                 actions=relative_rows(actions,b['start_tick'],b['end_tick']),
                                 techniques=relative_rows(links,b['start_tick'],b['end_tick'])) for b in bars]
                printed = deepcopy(guitar)
                _rebuild_bindings(printed,measures,deepcopy(guitar['notes']))
                self.assertEqual(validate_effective_bindings(printed)['techniques'],1)
                self.assertFalse(any(technique['to_note_id'] in e['note_ids'] for e in printed['attack_events']))

    def test_follow_cursor_anchors_the_visible_left_hand_target(self):
        from score_follow_schema import assemble, song_id

        c,project,guitar,snap,gate = pair_fixture(58,60,bass=True)
        technique, = plan_instrumental_techniques_v2(project)
        bars = c.project['timing']['measure_timeline']
        s = SimpleNamespace(clock=c,bars=bars,project=project,files={'guitar_pdf':dict(sha256='1'*64,pages=1)},
                            song_id=song_id('合成曲'),timing=dict(midi={},chords=[],sections=[]))
        raw = [dict(number=b['number'],plays=[b['number']],rect=[.1+.27*i,.3,.37+.27*i,.7],hits=[])
               for i,b in enumerate(bars)]
        for n in guitar['notes']:
            t = n['start_tick']
            raw[t//BAR]['hits'].append([t,.12+.27*(t//BAR)+.22*(t%BAR)/BAR,.41,.45,'tab'])
        rows = [[dict(bbox=[.07,.2,.93,.8],bars=raw)]]
        result = assemble(s,'guitar',[{}],rows)
        self.assertIn(technique['target_tick'],{t for t,_ in result['visits'][0]['anchors']})
        raw[0]['hits'] = [hit for hit in raw[0]['hits'] if hit[0]!=technique['target_tick']]
        with self.assertRaisesRegex(ValueError,'左手连音的跟谱拍位'):
            assemble(s,'guitar',[{}],rows)

    def test_hammer_pull_and_slides_render_finite_audio_without_replucks(self):
        for glide, chain in ((.06,True),(.73,False),(.73,True)):
            with self.subTest(glide=glide,chain=chain):
                c, project, guitar, snap, gate = pair_fixture(58,60,glide=glide,chain=chain)
                links = plan_instrumental_techniques_v2(project)
                self.assertEqual(len(links),2 if chain else 1)
                notes = project_legato(guitar,performance_notes(guitar))
                at = {n['id']:n for n in notes}
                audio = synthesize_guitar_samples(notes,c,audio_frames(c),[])
                right = {i for e in guitar['attack_events'] for i in e['note_ids']}
                self.assertTrue(np.isfinite(audio).all())
                self.assertLessEqual(float(np.abs(audio).max()),.881)
                for t in links:
                    a,b = at[t['from_note_id']], at[t['to_note_id']]
                    self.assertEqual((a['legato_out'],b['legato_in']),(t['kind'],t['kind']))
                    self.assertLess(b['velocity'],a['velocity'])
                    self.assertNotIn(b['id'],right)
                    i = round(c.seconds(t['target_tick'])*SAMPLE_RATE)
                    self.assertGreater(float(np.abs(audio[i:i+1000]).max()),.05)
                    self.assertLess(float(np.abs(np.diff(audio[i-2:i+3,0])).max()),.09)

    def test_piano_projection_and_audit_stop_at_original_piano_and_rests(self):
        c, target, project, guitar, snap, gate = copied_phrase()
        plan_instrumental_techniques_v2(project)
        actions = guitar_source_actions(guitar,precise=True)
        rows = snap['observations']['events']
        source, form = piano_fixture(c,rows,actions=actions,gate=gate)
        source.binding['accompaniment_policy_version'] = '3.11'
        source.accompaniment_v38 = snap
        transferred,_ = material(source,deepcopy(form))
        keys = [n for n in transferred if n['on_tick']==target]
        self.assertTrue(any(n['source_id'].startswith('guitar_note/') and n['guitar_note_source']['source_recovery_ref']
                            for n in keys))
        output = type('Arrangement',(),dict(notes=[dict(n,id=f'p{i}') for i,n in enumerate(keys)],source_decisions=[],
                                           form_plan=form))
        self.assertTrue(all(verify_source_note(source,n) for n in output.notes))
        audit = _music(source,output)
        self.assertFalse(audit['tone_errors'] or audit['rhythm_errors'])

        old_bar = snap['plan']['bars'][2]
        old_bar['routes']['piano']['mode'] = 'original_mirror'
        piano_note = observation(c,100,2*BAR+480,65,240,family='piano')
        rows.append(piano_note)
        snap['plan']['attacks'].append(100)
        mixed,_ = material(source,deepcopy(form))
        self.assertTrue(any(n['origin']=='piano_original' and n['pitch_midi']==65 for n in mixed))
        self.assertFalse(any(n['on_tick']==target and n['origin']=='guitar_picking' for n in mixed))

        muted = dict(gate,timeline_v38=[window(0,target,state='active'),
                                       window(target,target+60,state='ambient_rest'),
                                       window(target+60,c.total_ticks,state='active')])
        with self.assertRaisesRegex(ValueError,'休止门控'):
            verify_guitar_projection(snap,actions,muted,c)
        source.gate = muted
        self.assertFalse(any(verify_source_note(source,n) for n in keys))


class Offline(TestCase):
    def test_prepare_default_print_rebars_and_replays_protocol_eight(self):
        from accompaniment_plan_v38 import validate_snapshot
        from prepare_print_source import prepare_default_print

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(root),SMG_YOURMT3_EXPECTED='',
                                    SMG_YOURMT3_POLICY='required'))
        project,_ = pipeline_fixture.generate(root,version='3.11')
        original = json.dumps(project,ensure_ascii=False).encode()
        path = root/'project.json'
        path.write_bytes(original)
        timing = deepcopy(project['accepted_vocal_project']['timing'])
        baseline = project['instrumental_arrangement_v2']['replay']['evidence'][KEY]['acoustic_v311']['clock_digest']
        pipeline_fixture.rebar(project)
        with patch('accompaniment_observations_v311._source',return_value=None):
            prepare_default_print(project,root,path,sha256(original).hexdigest(),root/'route.json',{},
                                  timing['measure_timeline'],timing,True,None)
        guitar = project['arrangements']['guitar']
        voice = project['accepted_vocal_project']
        snapshot = guitar['instrumental_voice_replay']['instrumental_evidence'][KEY]
        self.assertEqual(snapshot['acoustic_v311']['bar_cqt_status'],'reprojected')
        self.assertNotEqual(snapshot['plan']['clock_digest'],baseline)
        validate_snapshot(snapshot,voice,protocol=8)
        with patch('accompaniment_observations_v311._source',side_effect=AssertionError):
            _, proof = replay_final_project(project['shared_analysis'],voice,guitar)
        self.assertTrue(proof['instrumental_arrangement_replayed'])

    def test_sweep_transition_generated_and_replayed_with_protocol_eight(self):
        from strum_interlude_v37 import Transitions

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(root),SMG_YOURMT3_EXPECTED='',
                                    SMG_YOURMT3_POLICY='required'))
        project,_ = pipeline_fixture.generate(root,version='3.11',intro=True)
        guitar = project['arrangements']['guitar']
        stroke = next(e for e in guitar['default_pattern_actions'] if e.get('realization_kind')=='transcribed_strum')
        self.assertTrue(guitar['instrumental_voice_replay']['performance_protocol']['version']==8)
        with patch('soundfile.read',side_effect=AssertionError('offline replay read a stem')):
            rebuilt,proof = replay_final_project(project['shared_analysis'],project['accepted_vocal_project'],guitar)
        self.assertTrue(proof['instrumental_arrangement_replayed'])
        self.assertEqual(_performance_data(rebuilt['arrangements']['guitar']),_performance_data(guitar))

        def commit(edition):
            # Use the swept strings and action timing the actual waveform produced.
            state = Transitions.__new__(Transitions)
            state.g = dict(attack_events=[],default_pattern_actions=[])
            t = stroke['start_tick']
            z = t+stroke['action_span_ticks']
            state.plan = dict(policy_version='v2.7',strum_bar_count=1,
                              bar_assignments=[dict(measure=stroke['measure']+1,start_tick=2*BAR,end_tick=3*BAR,
                                                    ranges=[[2*BAR,3*BAR]])])
            actual = edition['arrangements']['guitar']
            candidate = next(e for e in actual['default_pattern_actions'] if e['id']==stroke['id'])
            sounds = [n for n in actual['notes'] if n['id'] in candidate['note_ids']]
            state.accepted = [dict(section_id='handoff',incoming=[t,z],outgoing=[2*BAR,2*BAR],
                                   bar=dict(start_tick=t//BAR*BAR,end_tick=(t//BAR+1)*BAR,meter=[4,4]),
                                   removed=[],gestures=[dict(candidate)],notes=sounds)]
            state.retired = set()
            changes = state.commit([],[])
            self.assertEqual(changes[0]['action_ids'],[stroke['id']])
            self.assertEqual(state.g['attack_events'][0]['right_hand_duration_ticks'],stroke['action_span_ticks'])
            return state.plan['interlude_transitions']

        self.assertEqual(commit(project),commit(rebuilt))

    def test_protocol_eight_generation_replays_exactly_and_piano_snapshot_opens(self):
        from piano_v2_arrange import arrange_piano_v2
        from piano_v2_source import _source
        from piano_v2_stage import _pack_source, unpack

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(root),SMG_YOURMT3_EXPECTED='',
                                    SMG_YOURMT3_POLICY='required'))
        with (patch.object(pipeline_fixture,'fixture',side_effect=slow_score),
              patch.object(pipeline_fixture,'cache_fixture',side_effect=picking_cache)):
            project,_ = pipeline_fixture.generate(root,version='3.11')
        guitar = project['arrangements']['guitar']
        require_project_policy(project,'3.11')
        binding = guitar['instrumental_voice_replay']
        self.assertEqual((binding['performance_protocol']['version'],guitar['default_right_hand_policy_version'],
                          guitar['default_right_hand_plan']['technique_policy_version']),(8,'v2.7',2))
        self.assertEqual(len(guitar['instrumental_techniques']),4)
        self.assertEqual(len(guitar['notes']),32)
        with ExitStack() as stack:
            for name in ('soundfile.SoundFile','accompaniment_observations_v38.capture',
                         'strum_transcription_evidence.capture_acoustic_v311','polyphonic_ir_v3.load_ymt3_cache'):
                stack.enter_context(patch(name,side_effect=AssertionError(name)))
            rebuilt, result = replay_final_project(project['shared_analysis'],project['accepted_vocal_project'],guitar)
            self.assertTrue(result['instrumental_arrangement_replayed'])
            self.assertEqual(_performance_data(guitar),_performance_data(rebuilt['arrangements']['guitar']))

        track,voice,bars = delivery_parts(project)
        midi = root/'picking.mid'
        write_midi(midi,track,voice)
        source = _source('合成回放',deepcopy(project),bars,dict(mode='single'),midi.read_bytes())
        arrangement = arrange_piano_v2(source).to_dict()
        self.assertTrue(any(n['source_id'].startswith('guitar_note/') for n in arrangement['notes']
                            if n.get('source_id')))
        packet = root/'piano.json.gz'
        digest = sha256(json.dumps(arrangement,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        packet.write_bytes(_pack_source(source,arrangement,{},digest))
        saved, played = unpack(packet,original=project)
        self.assertEqual(saved.binding['performance_protocol'],8)
        self.assertEqual(vars(played),arrangement)

    def test_piano_packet_rejects_out_of_range_strings_lost_velocity_and_forged_note_id(self):
        from piano_v2_arrange import arrange_piano_v2
        from piano_v2_source import _digest, _source
        from piano_v2_stage import _pack_source, unpack

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ,SMG_YOURMT3_CACHE_DIR=str(root),SMG_YOURMT3_EXPECTED='',
                                    SMG_YOURMT3_POLICY='required'))
        with (patch.object(pipeline_fixture,'fixture',side_effect=slow_score),
              patch.object(pipeline_fixture,'cache_fixture',side_effect=picking_cache)):
            project,_ = pipeline_fixture.generate(root,version='3.11')
        track,voice,bars = delivery_parts(project)
        midi = root/'guitar.mid'
        write_midi(midi,track,voice)
        source = _source('合成投影',project,bars,dict(mode='single'),midi.read_bytes())
        arrangement = arrange_piano_v2(source).to_dict()
        digest = sha256(json.dumps(arrangement,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        clean = json.loads(gzip.decompress(_pack_source(source,arrangement,{},digest)))
        path = root/'piano.json.gz'
        for change in ('strings','velocities','note_id'):
            with self.subTest(change=change):
                packet = deepcopy(clean)
                actions = packet['guitar_actions_v38']
                action = next(e for e in actions if e.get('projection_kind')=='right_hand_picking')
                if change=='strings':
                    action['strings'][0] = 7
                elif change=='velocities':
                    action['velocities'] = []
                else:
                    action['note_sources'][0]['note_id'] = 'invented'
                binding = packet['binding']
                binding['guitar_actions_v38_digest'] = _digest(actions)
                binding['protocol_material']['metadata']['guitar_actions_v38_digest'] = _digest(actions)
                binding['protocol_digest'] = _digest(binding['protocol_material'])
                packet['arrangement']['binding'] = binding
                path.write_bytes(gzip.compress(json.dumps(packet).encode()))
                with self.assertRaisesRegex(ValueError,'投影'):
                    unpack(path)
