"""默认动作、手选、纸面回读和离线重放的协议验收。"""
from collections import Counter, defaultdict
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path, PureWindowsPath
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from xml.etree import ElementTree as ET

from guitar_performance_actions import (effective_actions, effective_action_for_note, effective_techniques,
    technique_endpoint_note_ids, swept_note_ids_effective, performance_measure_signature,
    validate_effective_bindings)
from guitar_pattern_performance import (performance_notes, action_signature, add_xml_actions,
    rhythm_events, strum_sustain_spans, draw_action_marks)
from guitar_pattern_selection import compile_selection, has_selection, assess_selection
from guitar_strum_notation import NS, swept_note_ids
from guitar_tab_marks import grip_tab_mark
from printed_guitar_baseline import (editor_project, extract, music_hash, read_stationary_score,
    read_performance_score, save_print_input, file_hash)
from test_guitar_finger_continuity import BINDINGS, library
from test_instrumental_rhythm_v2 import note, score, FRETS

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'HTML'), *sys.path]):
    from printing import jobs
    from printing.engine import verify_strums
    from printing.chord_guides import tab_mark


def sweep(tick, group, name='down'):
    group = sorted(group, key=lambda n: n['string'], reverse=name=='down')
    return dict(id=f'sweep_{tick}', start_tick=tick, kind='strum', action_span_ticks=120,
                strings=[n['string'] for n in group], note_ids=[n['id'] for n in group],
                direction=name, dynamic='mf', pattern_id='fixture', source_scope='vocal')


def fixture():
    ns, actions, techniques = [], [], []
    for t in (0,1920):
        group = [note(t, string=s, section='vocal', finger=d) for s, d in [(5,3),(4,2)]]
        ns.extend(group)
        actions.append(sweep(t,group))
        a = note(t+240,string=2,section='vocal',finger=1)
        b = dict(note(t+360,string=2,section='vocal',finger=3), fret=3, pitch_midi=62)
        ns.extend([a,b])
        techniques.append(dict(id=f'h_{t}',kind='hammer_on',from_note_id=a['id'],to_note_id=b['id'],
                               string=2,from_fret=1,to_fret=3,from_finger=1,to_finger=3,
                               start_tick=t+240,target_tick=t+360,right_hand_reattack=False))
    p = score(ns,count=2,kind='vocal')
    p['printed_default_source'] = dict(printed=[1,2],eligible=[1,2],binding_version=1)
    g = p['arrangements']['guitar']
    g.update(instrument='guitar',hand_positions=[], default_pattern_actions=actions,
             default_right_hand_plan=dict(version=1), instrumental_techniques=techniques)
    g['configuration']['maximum_fret'] = 20
    for h in g['readable_harmony']:
        h.update(default_shape='C', default_frets={str(s):f for s,f in FRETS.items()})
    return p, g, p['accepted_vocal_project']['timing']['measure_timeline']


def choose_second(p):
    plan = dict(ranges=[dict(start_measure=2,end_measure=2,choice=dict(pattern_id='A01'))])
    return compile_selection(p,plan)[0]


class ActionTests(unittest.TestCase):
    def test_default_readers_do_not_claim_a_user_selection(self):
        p,g,bars = fixture()
        before = deepcopy(p)
        self.assertFalse(has_selection(p))
        self.assertEqual(effective_actions(g),g['default_pattern_actions'])
        self.assertEqual(effective_action_for_note(g,'0-5')['direction'],'down')
        self.assertIsNone(effective_action_for_note(g,'missing'))
        self.assertEqual(swept_note_ids(g),{'0-5','0-4','1920-5','1920-4'})
        self.assertEqual(swept_note_ids_effective(g),swept_note_ids(g))
        self.assertEqual(technique_endpoint_note_ids(g),{'240-2','360-2','2160-2','2280-2'})
        self.assertEqual(validate_effective_bindings(g)['actions'],2)
        self.assertEqual(p,before)

    def test_override_intervals_include_silence_and_clip_crossing_span(self):
        p,g,_ = fixture()
        g['default_pattern_actions'] += [dict(id='cross',kind='hold',start_tick=1800,action_span_ticks=240)]
        g.update(selected_pattern_actions=[dict(id='stop',kind='stop',start_tick=2040,action_span_ticks=120)],
                 notation_regions=[dict(start_tick=1920,end_tick=3840,reason='explicit_selection')])
        self.assertTrue(has_selection(p))
        self.assertEqual([(e['id'],e['action_span_ticks']) for e in effective_actions(g)],
                         [('sweep_0',120), ('cross',120), ('stop',120)])
        self.assertEqual(g['default_pattern_actions'][-1]['action_span_ticks'],240)
        self.assertTrue(validate_effective_bindings(g)['valid'])

    def test_direct_measure_override_without_regions(self):
        p,g,_ = fixture()
        g['default_pattern_actions'][0]['measure'] = 1
        g['selected_pattern_actions'] = [dict(id='gap',kind='air',measure=1,start_tick=120,action_span_ticks=120)]
        self.assertEqual([e['id'] for e in effective_actions(g)],['gap','sweep_1920'])

    def test_compile_and_reject_orphan_even_under_override(self):
        p,g,_ = fixture()
        before = deepcopy(g)
        revised = choose_second(p)
        actual = revised['arrangements']['guitar']
        self.assertEqual(g,before)
        self.assertEqual(actual['default_pattern_actions'],g['default_pattern_actions'][:1])
        self.assertEqual(actual['instrumental_techniques'],g['instrumental_techniques'][:1])
        self.assertEqual(len(effective_actions(actual)),9)
        self.assertTrue(assess_selection(revised,p)['valid'])
        actual['default_pattern_actions'].append(g['default_pattern_actions'][1])
        with self.assertRaises(ValueError):
            validate_effective_bindings(actual)
        self.assertFalse(assess_selection(revised,p)['valid'])

    def test_orphan_wrong_onset_duplicate_and_empty_attack_rejected(self):
        for change in ('deleted','onset','duplicate','empty','attack','wrong_string','gap'):
            with self.subTest(change=change):
                p,g,_ = fixture()
                if change == 'deleted':
                    g['notes'].pop(0)
                if change == 'onset':
                    g['notes'][0]['start_tick'] += 1
                if change == 'duplicate':
                    g['default_pattern_actions'] *= 2
                if change == 'empty':
                    g['attack_events'] = [dict(kind='stop',start_tick=0,note_ids=[])]
                if change == 'attack':
                    g['attack_events'] = [dict(kind='pluck',start_tick=0,note_ids=['lost'])]
                if change == 'wrong_string':
                    g['notes'][3]['string'] = 3
                if change == 'gap':
                    g['notes'][2]['end_tick'] -= 1
                with self.assertRaises(ValueError):
                    validate_effective_bindings(g)
                self.assertFalse(assess_selection(p)['valid'])

    def test_signature_is_relative_and_tracks_direction_technique_sustain_pickup(self):
        p,g,bars = fixture()
        def sig(i):
            return performance_measure_signature(p,bars[i])
        self.assertEqual(sig(0),sig(1))
        g['default_pattern_actions'][1] = sweep(1920,g['notes'][4:6],'up')
        self.assertNotEqual(sig(0),sig(1))
        g['default_pattern_actions'][1] = sweep(1920,g['notes'][4:6])
        g['instrumental_techniques'][1]['kind'] = 'slide'
        self.assertNotEqual(sig(0),sig(1))
        g['instrumental_techniques'][1]['kind'] = 'hammer_on'
        g['notes'][-1]['end_tick'] += 1
        self.assertNotEqual(sig(0),sig(1))
        g['notes'][-1]['end_tick'] -= 1
        bars[1]['pickup'] = True
        self.assertNotEqual(sig(0),sig(1))

    def test_silent_actions_in_xml_rhythm_and_sustain_only(self):
        p,g,_ = fixture()
        for n in g['notes'][:2]:
            n['end_tick'] = 240
        g['default_pattern_actions'].append(dict(id='air',kind='air',start_tick=120,action_span_ticks=120))
        self.assertEqual(len(performance_notes(g)),len(g['notes']))
        self.assertEqual(action_signature(g,0,240)[1][2],'air')
        self.assertEqual(rhythm_events(g,0,240,{0:g['notes'][:2]}),[(0,120),(120,120)])
        self.assertEqual(strum_sustain_spans(g,0,240)[0]['end_tick'],240)
        root = ET.fromstring('<score><part><measure/><measure/></part></score>')
        add_xml_actions(root,g,1920)
        self.assertEqual(len(root.findall('part/measure/direction')),3)
        self.assertEqual(g['attack_events'],[])

    def test_one_measure_xml_rebases_defaults_and_ignores_other_manual_measures(self):
        from export_timing_revision import shift_rows
        p,g,bars = fixture()
        # The local XML writer shifts notes and the manual table but leaves the
        # attack ledger and the default table on the original performance clock.
        for view in (g, choose_second(p)['arrangements']['guitar']):
            for bar in bars:
                t = bar['start_tick']
                root = ET.fromstring('<score><part><measure/></part></score>')
                local = dict(view, notes=shift_rows([n for n in view['notes'] if t<=n['start_tick']<t+1920],t),
                             selected_pattern_actions=shift_rows(view.get('selected_pattern_actions',[]),t),
                             notation_regions=shift_rows(view.get('notation_regions',[]),t))
                add_xml_actions(root,local,1920)
                expected = [e['id']+'_action' for e in effective_actions(view) if t<=e['start_tick']<t+1920]
                self.assertCountEqual([e.attrib['id'] for e in root.findall('part/measure/direction')],expected)

    def test_clipped_first_diagram_cannot_move_vocal_actions_into_outro_xml(self):
        from export_timing_revision import build_xml, inspect_xml, local_view
        from score_export import key_definition
        p, g, bars = fixture()
        voice = p['accepted_vocal_project']
        voice.update(title='试奏', events=[], tempo_events=[dict(tick=0, bpm=120)],
                     notation=dict(key=key_definition('C:major')))
        p['shared_analysis'].update(input_binding=dict(vocal_project_sha256='fixture'),
            sections=[dict(kind=kind, label=kind, start_tick=b['start_tick'], end_tick=b['end_tick'])
                      for b, kind in zip(bars, ('vocal', 'outro'))])
        for chord in g['readable_harmony']:
            chord['key'] = voice['notation']['key']
        g['fingering_diagrams'] = [dict(start_tick=884, end_tick=1920, chord_id='c0')]
        g['notes'] = [n for n in g['notes'] if n['start_tick'] < 1920] + [note(1920), note(2160)]
        g['default_pattern_actions'] = g['default_pattern_actions'][:1]
        for tick in (1200, 1440, 1680):
            n = note(tick)
            g['notes'].append(n)
            g['default_pattern_actions'].append(dict(id=f'p{tick}', kind='pluck', start_tick=tick,
                action_span_ticks=120, note_ids=[n['id']], strings=[3]))
        g['notes'].sort(key=lambda n: n['start_tick'])
        before = deepcopy(p)
        self.assertEqual(len(effective_actions(g)), 4)
        xml = build_xml(p, 'guitar')
        self.assertTrue(inspect_xml(xml, bars, 'guitar')['valid'])
        first, outro = xml.findall('part/measure')
        self.assertEqual(sorted(int(d.findtext('offset')) for d in first.findall('direction[@id]')),
                         [0, 1200, 1440, 1680])
        self.assertEqual(outro.findall('direction[@id]'), [])
        self.assertEqual(effective_actions(local_view(p, bars[1], 'guitar')[2]), [])
        self.assertEqual(p, before)

    def test_unanchored_legacy_view_never_uses_diagram_offset(self):
        from export_timing_revision import shift_rows
        _, g, bars = fixture()
        tick = bars[1]['start_tick']
        old = dict(g, notes=[note(0, string=1)], fingering_diagrams=shift_rows(
            [dict(chord_id='c0', start_tick=240, end_tick=tick)], tick))
        xml = ET.fromstring('<score><part><measure/></part></score>')
        add_xml_actions(xml, old, tick)
        self.assertFalse(xml.findall('part/measure/direction'))

    def test_pickup_and_manual_region_have_the_same_actions_as_global_playback(self):
        from export_timing_revision import local_view
        from score_export import key_definition
        p, _, bars = fixture()
        p = choose_second(p)
        g = p['arrangements']['guitar']
        p['accepted_vocal_project'].update(events=[], tempo_events=[dict(tick=0, bpm=120)],
                                            notation=dict(key=key_definition('C:major')))
        g['default_pattern_actions'].extend([
            dict(id='air', kind='air', start_tick=960, action_span_ticks=120),
            dict(id='release', kind='hold', start_tick=1800, action_span_ticks=240)])
        views = [dict(bars[0], end_tick=960, pickup=True), dict(bars[0], start_tick=960, meter=[2, 4]), bars[1]]
        original = deepcopy(p)
        for bar in views:
            start, end = bar['start_tick'], bar['end_tick']
            local = local_view(p, bar, 'guitar')[2]
            expected = [(e['id'], e['start_tick'] - start, e['action_span_ticks']) for e in effective_actions(g)
                        if start <= e['start_tick'] < end]
            self.assertEqual([(e['id'], e['start_tick'], e['action_span_ticks']) for e in effective_actions(local)],
                             expected)
            xml = ET.fromstring('<score><part><measure/></part></score>')
            add_xml_actions(xml, local, end - start)
            self.assertCountEqual([(d.get('id'), int(d.findtext('offset'))) for d in xml.findall('part/measure/direction')],
                                  [(name + '_action', offset) for name, offset, _ in expected])
        self.assertEqual(p, original)

    def test_default_audio_is_projected_once(self):
        from score_audio_delivery import delivery_parts
        from test_score_audio_delivery import project_with
        _,g,_ = fixture()
        p = project_with(g['notes'])
        p['arrangements']['guitar'] = g
        before = deepcopy(g)
        track,_,_ = delivery_parts(p)
        self.assertEqual([n['start_tick'] for n in performance_notes(track)][:2],[0,4])
        self.assertEqual(g,before)
        self.assertFalse(has_selection(p))

    def test_both_audio_routes_use_per_visit_default_strum_delay_once(self):
        from score_audio_delivery import delivery_parts
        from test_score_audio_delivery import project_with, set_performance_edition
        p,g,_ = fixture()
        ns = [n for n in g['notes'] if n['start_tick'] in (0,1920)]
        project = project_with(ns)
        guitar = project['arrangements']['guitar']
        guitar['default_pattern_actions'] = g['default_pattern_actions']
        for n in ns:
            n['default_action_id'] = f"sweep_{n['start_tick']}"
        bars = project['accepted_vocal_project']['timing']['measure_timeline']
        route = dict(actual_measure_timeline=bars,blocks=[dict(canonical_first=1,length_bars=1,
                     occurrences=[dict(first=1),dict(first=2)]),dict(canonical_first=3,length_bars=1,
                     occurrences=[dict(first=3)])])
        track,_,_ = delivery_parts(project,print_plan=route)
        self.assertEqual([n['start_tick'] for n in performance_notes(track)],[0,4,1920,1924])
        guitar['default_pattern_actions'][1] = sweep(1920,ns[2:],'up')
        row = dict(notes=[dict(at=0,length=120,string=n['string'],fret=n['fret'],
                               pitch=n['pitch_midi'],velocity=75) for n in ns[:2]])
        set_performance_edition(project,[row,row,dict(notes=[])])
        track,_,_ = delivery_parts(project)
        self.assertEqual([(n['start_tick'],n['string']) for n in performance_notes(track)],
                         [(0,5),(4,4),(1920,4),(1924,5)])
        self.assertEqual(track['notes'][2]['default_action_id'],'sweep_1920')

    def test_endpoints_force_numeric_tab(self):
        p,g,bars = fixture()
        ids = technique_endpoint_note_ids(g)
        grip = dict(frets=FRETS)
        self.assertEqual(grip_tab_mark(grip,2,1,note_id='240-2',endpoint_ids=ids),'1')
        self.assertEqual(grip_tab_mark(grip,2,1,note_id='other',endpoint_ids=ids),'×')
        node = ET.Element('g',{'data-note-id':'240-2','data-string':'2','data-fret':'1','data-start-tick':'240'})
        self.assertEqual(tab_mark(node,1,[1],bars,{'technique_endpoint_note_ids':ids},'×'),'1')
        g['notes'].pop(3)
        self.assertEqual(len(effective_techniques(g)),1)
        self.assertNotIn('240-2',technique_endpoint_note_ids(g))

    def test_performance_grip_prints_numeric_endpoints_only_at_their_own_tick(self):
        from guitar_tab_marks import performance_print_view
        from printing.performance import grip_windows, performance_tab_mark
        p,g,bars = fixture()
        form = dict(measures=[dict(grips=[dict(at=0,grip=dict(name='C',capo=0,frets=FRETS))]) for _ in bars])
        view = performance_print_view(form,bars,g)
        self.assertEqual(view['measures'][0],view['measures'][1])
        self.assertNotIn('actions',form['measures'][0])
        windows = grip_windows(view,bars,g)
        self.assertEqual(performance_tab_mark(windows,[0,1],240,2,1),'1')
        self.assertEqual(performance_tab_mark(windows,[0,1],480,2,1),'×')

    def test_print_preparation_is_gated_by_version(self):
        p,g,_ = fixture()
        self.assertIn('guitar_performance_actions',jobs.PRINT_MUSIC_MODULES)
        self.assertIn('guitar_finger_continuity',jobs.PRINT_MUSIC_MODULES)
        self.assertEqual(jobs.DEFAULT_RIGHT_HAND_VERSION,2)
        self.assertTrue(jobs.needs_default_right_hand_preparation(p))
        with patch.object(jobs,'DEFAULT_RIGHT_HAND_VERSION',2):
            self.assertTrue(jobs.needs_default_right_hand_preparation(p))
            g['default_right_hand_plan']['version'] = 2
            self.assertFalse(jobs.needs_default_right_hand_preparation(p))
            del g['default_right_hand_plan']
            p['right_hand_selection'] = dict(version=1)
            self.assertFalse(jobs.needs_default_right_hand_preparation(p))


class TransactionTests(unittest.TestCase):
    def test_replay_resolves_foreign_print_paths_within_library(self):
        from instrumental_finalization_v2 import _replay_path
        workspace = Path(__file__).resolve().parents[2]
        with patch('workspace_location.historical_roots', return_value=(PureWindowsPath('E:/songs'),)):
            for item in ('score', 'score/project.json', 'score/guitar/repeat_plan.json'):
                suffix = '可编辑工程/曲目/版本/' + item
                self.assertEqual(_replay_path('E:/songs/' + suffix), workspace / suffix)
                if sys.platform == 'win32':
                    self.assertEqual(_replay_path('/home/user/' + workspace.name + '/' + suffix), workspace / suffix)
            with self.assertRaises(ValueError):
                _replay_path('E:/songs/可编辑工程/../../other.json')

    def test_last_validation_failure_cannot_commit_harmony_or_notes(self):
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        p,g,_ = fixture()
        before = deepcopy(p)
        def change(value, **kwargs):
            value['arrangements']['guitar']['notes'].clear()
            value['harmony_v2'].clear()
        with patch('harmony_v2_guitar.apply', side_effect=change), \
             patch('instrumental_arrangement_v2.rebuild_instrumentals_v2',return_value={'status':'no_audio_or_cache'}), \
             patch('instrumental_rhythm_v2.stabilize_instrumental_rhythm_v2',side_effect=ValueError('injected')), \
             self.assertRaisesRegex(ValueError,'injected'):
            prepare_default_instrumentals(p,source_dir=None)
        self.assertEqual(p,before)
        self.assertIs(g,p['arrangements']['guitar'])

    def test_outer_preparation_restores_once_and_uses_previous_evidence_when_offline(self):
        import instrumental_arrangement_v2 as layer
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        from test_instrumental_v2 import fixture as seed, rebuild, observed, span
        p = seed()
        old = rebuild(p,[observed(960,67)],[span(960,1920)],[span(0,960)])
        previous = deepcopy(old['replay']['evidence'])
        with patch.object(layer,'_restore',wraps=layer._restore) as restore, \
             patch('harmony_v2_guitar.apply') as harmony:
            prepare_default_instrumentals(p,source_dir=None)
        restore.assert_called_once()
        harmony.assert_called_once()
        report = p['instrumental_arrangement_v2']
        self.assertEqual(report['evidence_mode'],'bound_offline_replay')
        self.assertEqual(report['replay']['evidence']['digest'],previous['digest'])
        self.assertEqual(old['replay']['evidence'],previous)
        self.assertEqual(report['diagnostics'],old['diagnostics'])

    def test_bound_fields_are_independent_and_cannot_be_removed_or_modified(self):
        from harmonic_drum_adaptive import refresh_shared
        from instrumental_finalization_v2 import bind_print_voice, replay_final_project
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        from test_harmonic_drum_adaptive import source_project
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            p,path,cache = source_project(folder)
            p['shared_analysis'] = refresh_shared(p['shared_analysis'],p['accepted_vocal_project'],(cache.parent,))
            prepare_default_instrumentals(p,source_dir=folder)
            g = p['arrangements']['guitar']
            fields = dict(default_right_hand_plan={'version':1},
                          default_pattern_actions=[dict(id='gap',kind='hold',start_tick=0,action_span_ticks=120)],
                          instrumental_techniques=[],pure_strum_sections=[],default_right_hand_policy_version=1,
                          default_right_hand_config_digest=sha256(b'fixture').hexdigest())
            g.update(fields)
            bind_print_voice(p,path,file_hash(path),folder/'missing.json')
            def replay(guitar):
                return replay_final_project(p['shared_analysis'],p['accepted_vocal_project'],guitar)[0]
            with patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError('online')):
                rebuilt = replay(g)['arrangements']['guitar']
                self.assertEqual({k:rebuilt[k] for k in fields},fields)
                for key in fields:
                    for delete in (False,True):
                        with self.subTest(key=key,delete=delete):
                            bad = deepcopy(g)
                            if delete:
                                del bad[key]
                            else:
                                bad[key] = 'tampered'
                            with self.assertRaisesRegex(ValueError,'默认右手'):
                                replay(bad)
                for key in ('version','digest','fields'):
                    bad = deepcopy(g)
                    bad['instrumental_voice_replay']['performance_protocol'][key] = None
                    with self.assertRaisesRegex(ValueError,'默认右手'):
                        replay(bad)
                old = deepcopy(g)
                del old['instrumental_voice_replay']['performance_protocol']
                with self.assertRaisesRegex(ValueError,'旧版'):
                    replay(old)


    @unittest.skipUnless(BINDINGS.is_file(), '本机发行清单未安装')
    def test_twenty_historical_bindings_without_acoustic_analysis(self):
        from instrumental_finalization_v2 import replay_final_project
        folders = library()
        self.assertEqual(len(folders),20)
        with patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError('重新门控')), \
             patch('instrumental_arrangement_v2.extract_melody',side_effect=AssertionError('重新提取旋律')), \
             patch('harmonic_drum_adaptive.read_cached_feature',side_effect=AssertionError('重新读取声学缓存')):
            for d in folders:
                with self.subTest(source=d.name):
                    project = json.loads((d/'prepared/project.json').read_bytes())
                    g = project['arrangements']['guitar']
                    rebuilt, report = replay_final_project(project['shared_analysis'],
                                                           project['accepted_vocal_project'],g)
                    self.assertTrue(report['instrumental_arrangement_replayed'])
                    self.assertEqual(rebuilt['instrumental_arrangement_v2'],project['instrumental_arrangement_v2'])


class BaselineTests(unittest.TestCase):
    def test_stationary_arrow_recovers_each_real_string_and_rejects_tampering(self):
        p,g,bars = fixture()
        guide = dict(grips={'C':dict(name='C',frets=FRETS)},spans=[dict(start=0,end=3840,shape='C')])
        plan = dict(actual_measure_timeline=bars,blocks=[dict(canonical_first=1,length_bars=1,
                                                             occurrences=[dict(first=1),dict(first=2)])])
        root = ET.Element(NS+'svg')
        unit = ET.SubElement(root,NS+'g',{'data-print-measure':'1'})
        tab = ET.SubElement(unit,NS+'g',{'data-shared-tab':'true'})
        for s in range(6):
            y = str(337+18*s)
            ET.SubElement(tab,NS+'line',{'class':'tab-string-line','y1':y,'y2':y,'x1':'1','x2':'200'})
        ET.SubElement(tab,NS+'line',{'data-rhythm-tick':'0','x1':'50'})
        draw_action_marks(tab,g,0,240,lambda tick: 50)
        self.assertEqual(verify_strums([root],p)['swept_note_references'],2)
        with TemporaryDirectory() as tmp:
            d = Path(tmp)
            folder = d/'printed/evidence'
            folder.mkdir(parents=True)
            (folder/'左手参考图.json').write_text(json.dumps(guide),encoding='utf8')
            path = folder/'row_01.svg'
            ET.ElementTree(root).write(path)
            rows = read_stationary_score(d,p,plan)
            for m in rows:
                self.assertEqual([n['string'] for n in m['notes']],[5,4])
                self.assertEqual(m['actions'][0]['direction'],'down')
                self.assertEqual(m['actions'][0]['action_span_ticks'],120)
            tab.find(NS+"g[@data-action-id]").set('data-action-duration','240')
            ET.ElementTree(root).write(path)
            with self.assertRaises(ValueError):
                read_stationary_score(d,p,plan)

    def test_form_readback_keeps_actions_techniques_and_baseline_hash(self):
        p,g,bars = fixture()
        measures = []
        for t in (0,1920):
            ns = [dict(at=n['start_tick']-t, length=120, string=n['string'],fret=n['fret'],pitch=n['pitch_midi'])
                  for n in g['notes'] if t <= n['start_tick'] < t+1920]
            measures.append(dict(grips=[],notes=ns,editable=True))
        p['guitar_performance_edition'] = dict(measures=measures)
        with TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d/'printed').mkdir()
            (d/'printed/吉他弹唱反复谱.html').write_text('<g data-plays="1,2" data-bar="1"></g>',encoding='utf8')
            rows = read_performance_score(d,p,bars)
        self.assertEqual(rows[1]['printed_measure'],1)
        self.assertEqual(rows[1]['actions'][0]['at'],0)
        self.assertEqual(rows[1]['techniques'][0]['target_at'],360)
        rows[0]['rests'] = [dict(at=480,length=1440)]
        baseline = dict(measures=rows,route_sha256='route',prepared_sha256='prepared')
        for key in ('rests','actions','techniques'):
            changed = deepcopy(baseline)
            changed['measures'][0][key].clear()
            self.assertNotEqual(music_hash(changed),music_hash(baseline))

    def test_editor_rebuilds_repeated_techniques_and_attacks(self):
        p,g,bars = fixture()
        for h in g['readable_harmony']:
            h['key'] = dict(tonic_pc=0)
        g['attack_events'] = deepcopy(g['default_pattern_actions'])
        g['default_pattern_actions'].pop()
        g['instrumental_techniques'].pop()
        rows = [dict(printed_measure=1,start=t,end=t+1920,capo=0,
                     grips=[dict(at=0,name='C',frets={str(s):f for s,f in FRETS.items()})],
                     notes=[dict(source_id=n['id'],at=n['start_tick'],length=120,string=n['string'],fret=n['fret'])
                            for n in g['notes'][:4]]) for t in (0,1920)]
        base = dict(measures=rows,song='演奏',default_pdf_sha256='pdf',prepared_sha256='p',route_sha256='r')
        result = editor_project(Path('.'),base,prepared_project=p)
        current = result['arrangements']['guitar']
        self.assertTrue(validate_effective_bindings(current)['valid'])
        self.assertEqual(len(current['instrumental_techniques']),2)
        self.assertEqual(len(technique_endpoint_note_ids(current)),4)
        self.assertEqual(len(swept_note_ids(current)),4)
        self.assertTrue(current['instrumental_techniques'][1]['from_note_id'].startswith('default_note_2_'))
        self.assertEqual(performance_measure_signature(result,bars[0]),performance_measure_signature(result,bars[1]))

    def test_saved_form_supports_mixed_actions_and_checks_every_visit(self):
        p,g,bars = fixture()
        candidate = choose_second(p)
        with TemporaryDirectory() as tmp:
            d = Path(tmp)
            prepared = d/'prepared'
            (prepared/'guitar').mkdir(parents=True)
            route = prepared/'guitar/repeat_plan.json'
            route.write_text(json.dumps(dict(actual_measure_timeline=bars)),encoding='utf8')
            path = prepared/'project.json'
            path.write_text(json.dumps(dict(guitar_performance_edition=dict(measures=[{},{}]))),encoding='utf8')
            (prepared/'performance_voice.json').write_text('[]')
            meta = candidate['printed_default_source']
            meta.update(route=file_hash(route),prepared=file_hash(path),pdf='pdf')
            save_print_input(candidate,d,d/'out')
            saved = json.loads((d/'out/project.json').read_bytes())['guitar_performance_edition']['measures']
            self.assertEqual([len(m['actions']) for m in saved],[1,8])
            self.assertEqual(saved[0]['techniques'][0]['kind'],'hammer_on')
            meta['printed'] = [1,1]
            with self.assertRaisesRegex(ValueError,'禁止只印第一遍'):
                save_print_input(candidate,d,d/'bad')
            self.assertFalse((d/'bad').exists())

    @unittest.skipUnless(BINDINGS.is_file(), '本机发行清单未安装')
    def test_twenty_editors_and_injected_strums_in_memory(self):
        folders = library()
        self.assertEqual(len(folders),20)
        old_lost = total = injected = lost = 0
        for folder in folders:
            with self.subTest(source=folder.name):
                previous = json.loads((folder/'editor/project.json').read_bytes())['arrangements']['guitar']
                old_lost += len({i for e in previous['attack_events'] for i in e['note_ids']}
                                - {n['id'] for n in previous['notes']})
                legacy = json.loads((folder/'演奏基准.json').read_bytes())
                current_base = extract(folder,folder/'已发布默认谱.pdf')
                for m in current_base['measures']:
                    self.assertTrue({'actions','rests','techniques'} <= m.keys())
                prepared = json.loads((folder/'prepared/project.json').read_bytes())
                g = prepared['arrangements']['guitar']
                groups = defaultdict(dict)
                for n in g['notes']:
                    if n['end_tick']-n['start_tick'] >= 120:
                        groups[n['start_tick']][n['string']] = n
                # Only inject pairs of adjacent, actually sounding strings on printed source bars.
                available = {(m['start']+n['at'],n['string'],n['fret'])
                             for i,m in enumerate(legacy['measures'],1) if m['printed_measure']==i for n in m['notes']}
                events = []
                for t,group in groups.items():
                    pair = next(([group[s],group[s+1]] for s in group if s+1 in group and
                                 all((t,x,group[x]['fret']) in available for x in (s,s+1))), None)
                    if pair:
                        events.append(sweep(t,pair))
                self.assertTrue(events)
                for simulation in (False,True):
                    if simulation:
                        # 新版实印小节自带动作，优先于工程动作。只在内存模拟
                        # 旧版缺少这一列的输入，并随新扫弦一起更新音符的反向引用。
                        for measure in legacy['measures']:
                            measure.pop('actions', None)
                        injected_ids = {nid:e['id'] for e in events for nid in e['note_ids']}
                        for n in g['notes']:
                            n.pop('default_action_id', None)
                            if n['id'] in injected_ids:
                                n['default_action_id'] = injected_ids[n['id']]
                        g['default_pattern_actions'] = events
                    out = editor_project(folder, legacy if simulation else current_base, prepared_project=prepared)
                    current = out['arrangements']['guitar']
                    self.assertFalse(has_selection(out))
                    validate_effective_bindings(current)
                    active = {n['id']:n['start_tick'] for n in current['notes']}
                    for event in current['attack_events']+effective_actions(current):
                        total += len(event['note_ids'])
                        lost += sum(active.get(i)!=event['start_tick'] for i in event['note_ids'])
                    if simulation:
                        actual = effective_actions(current)
                        self.assertGreaterEqual(len(actual),len(events))
                        self.assertTrue(all(e['kind']=='strum' and e['pattern_id']=='fixture' for e in actual))
                        self.assertLessEqual({(e['start_tick'],tuple(e['strings'])) for e in events},
                                             {(e['start_tick'],tuple(e['strings'])) for e in actual})
                        injected += len(actual)
        self.assertEqual(lost,0)
        print(f'编辑器 {len(folders)} 套，旧失效编号 {old_lost}，模拟扫弦展开 {injected} 次，两轮引用 {total}，失效 {lost}')
