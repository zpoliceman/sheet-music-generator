"""连续指法、横按、击勾滑弦和本机发行曲库的只读验收。"""
from copy import deepcopy
from itertools import groupby
import json
from pathlib import Path
from types import SimpleNamespace
import unittest

from regression_songs import SONGS
from guitar_finger_continuity import (can_apply_technique, solve_continuous_fingerings as solve,
                                     validate_finger_continuity as validate)

ROOT = Path(__file__).resolve().parents[2]
BINDINGS = ROOT/'maintained/release_v31_arm4_evidence/right_hand_bindings.json'
CLOCK = SimpleNamespace(seconds=lambda t: t/960)


def library():
    entries = json.loads(BINDINGS.read_bytes())['entries']
    return [ROOT/'程序/HTML/runtime/default_right_hand_sources'/e['version'] for e in entries.values()]


def note(name, start, fret, finger, string=2, length=120, **extra):
    return dict(id=name, start_tick=start, end_tick=start+length, string=string, fret=fret,
                finger=finger, **extra)


def pair(kind, a, b, *others, **fields):
    report = validate(dict(notes=[a, b, *others], **fields), {})
    return report['valid'] and can_apply_technique(report['timeline'], a, b, kind, clock=CLOCK)


@unittest.skipUnless(BINDINGS.is_file(), '本机发行清单未安装')
@unittest.skipUnless(SONGS, "未配置本机回归曲库")
class GenerationTests(unittest.TestCase):
    def test_23_default_scores_stage_two(self):
        from harmonic_drum_adaptive import print_cache_dirs, refresh_shared
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        from listening_meter_projection import project_score
        from listening_score_decisions import apply_decisions
        from test_harmony_v2_round1 import library_sources, load_source
        from guitar_performance_actions import validate_effective_bindings
        from guitar_pattern_performance import performance_notes
        from approved_guitar_grips import require_printed
        from accompaniment_arrange import TUNING
        from reviewed_guitar_picking import verified_reviews

        sources = library_sources()
        self.assertEqual(len(sources),23)
        matched = instrumentals = new_notes = halves = 0
        print('歌曲 | 拍号 | 每分钟拍数 | 主型 | 切换 | 分解 | 合拨 | 扫弦 | 局部回退 | 器乐一致音数 | 冲突 | 绑定')
        for song,path in sources.items():
            with self.subTest(song=song):
                p,route = load_source(path)
                voice = p['accepted_vocal_project']
                native = voice['timing'].get('measure_timeline', [])
                p['shared_analysis'] = refresh_shared(p['shared_analysis'],voice,print_cache_dirs(path.parent))
                project_score(p)
                apply_decisions(p)
                options = dict(source_dir=path.parent,voice_policy_version='3.2',
                               repeat_plan={**route,'instrumental_source_timeline':native})
                old = deepcopy(p)
                prepare_default_instrumentals(p,**options)
                evidence = p['instrumental_arrangement_v2']['replay']['evidence']
                # 新版替换器乐段后，仍用原版本的入账策略执行完整 Stage 2 对照。
                actual = p['arrangements']['guitar']
                if actual.get('pure_strum_sections'):
                    from verify_instrumental_pure_strum import stage_two_evidence
                    stage_two = stage_two_evidence(evidence)
                    p = deepcopy(old)
                    prepare_default_instrumentals(p,**options,bound_evidence=stage_two)
                    def unchanged(guitar):
                        return [n for n in guitar['notes'] if not any(
                            s['start_tick']<=n['start_tick']<s['end_tick'] for s in actual['pure_strum_sections'])]
                    self.assertEqual(unchanged(actual),unchanged(p['arrangements']['guitar']))
                    self.assertTrue(validate_effective_bindings(actual)['valid'])
                    self.assertTrue(validate(actual,voice)['valid'])
                prepare_default_instrumentals(old,**options,bound_evidence=evidence,legacy_right_hand=True)
                g = p['arrangements']['guitar']
                plan = g['default_right_hand_plan']
                self.assertEqual(plan['version'],2)
                self.assertEqual(p['harmony_v2']['measures'],old['harmony_v2']['measures'])
                self.assertTrue(1 <= len(plan['main_patterns']) <= 3)
                runs = [list(items) for _,items in groupby(plan['bar_assignments'],lambda b:b['main_pattern'])]
                self.assertEqual(len(runs)-1,plan['macro_switches'])
                self.assertLessEqual(plan['macro_switches'],3)
                if len(runs)>1:
                    self.assertTrue(all(sum(b['full'] for b in run)>=4 for run in runs))
                self.assertEqual(sum(plan[k+'_bar_count'] for k in ('arpeggio','pinch','strum')),
                                 len(plan['bar_assignments']))
                if song in (SONGS['folded_verse'], SONGS['arpeggio_1'], SONGS['arpeggio_2']):
                    self.assertEqual(plan['strum_bar_count'],0)
                if song in (SONGS['strum_1'], SONGS['eb_chorus'], SONGS['c_coda'], SONGS['strum_2'], SONGS['strum_3']):
                    self.assertGreater(plan['strum_bar_count'],0)
                intervals = [(s['start_tick'],s['end_tick']) for s in p['shared_analysis']['sections']
                             if s['kind'] in ('intro','interlude','outro')]
                def instrumental(project):
                    return [n for n in project['arrangements']['guitar']['notes']
                            if n.get('section')!='vocal' or any(a<=n['start_tick']<z for a,z in intervals)]
                inst,before = instrumental(p),instrumental(old)
                self.assertEqual(len(inst),len(before))
                for n,prior in zip(inst,before):
                    self.assertEqual(n,prior)
                self.assertEqual(verified_reviews(p),verified_reviews(old))
                binding = validate_effective_bindings(g)
                self.assertTrue(binding['valid'])
                self.assertEqual(len(performance_notes(g)),len(g['notes']))
                report = validate(g,p['accepted_vocal_project'])
                self.assertTrue(report['valid'],report['errors'][:4])
                measures = p['harmony_v2']['measures']
                chords = {e['chord_id']:(b,e) for b in measures for e in b['events']}
                played = {}
                for n in g['notes']:
                    if not n.get('default_action_id'):
                        continue
                    b,e = chords[n['chord_id']]
                    a,z = b['start_tick']+e['at'],b['start_tick']+e['end_at']
                    self.assertTrue(a<=n['start_tick']<n['end_tick']<=z)
                    self.assertGreaterEqual(n['end_tick']-n['start_tick'],120)
                    grip = require_printed(e['shape_name'],[(s,e['frets'].get(str(s),-1)) for s in range(6,0,-1)],a)
                    self.assertEqual(grip['id'],e['grip_id'])
                    self.assertEqual(e['frets'][str(n['string'])],n['fret'])
                    self.assertEqual(TUNING[n['string']]+n['fret']+e['capo'],n['pitch_midi'])
                    self.assertEqual(n['finger'],grip['建议手指_按弦号'].get(str(n['string']),0))
                    self.assertGreater(n['hand_position'],0)
                    self.assertEqual(n['section'],'vocal')
                    played.setdefault(n['chord_id'],set()).add(n['pitch_midi']%12)
                    new_notes += 1
                for key,pcs in played.items():
                    b,e = chords[key]
                    if e['end_at']-e['at']!=960 or 'sus' in e['quality']:
                        continue
                    self.assertTrue(pcs & {(e['root_pc']+i)%12 for i in (3,4)},(key,e['shape_name'],pcs))
                    halves += 1
                meter = ','.join(dict.fromkeys(b['meter'] for b in measures))
                stats = [song,meter,plan['bpm'],','.join(plan['main_patterns']),plan['macro_switches'],
                         plan['arpeggio_bar_count'],plan['pinch_bar_count'],plan['strum_bar_count'],
                         len(plan['local_fallback_bars']),len(inst),len(report['errors']),'通过']
                print(' | '.join(map(str,stats)),flush=True)
                instrumentals += len(inst)
                matched += 1
        self.assertEqual(matched,23)
        print(f'{matched} 首，器乐逐音一致 {instrumentals} 音，默认右手 {new_notes} 音，含三音的两拍和弦 {halves} 个')


class TechniqueTests(unittest.TestCase):
    def test_open_hammer(self):
        self.assertTrue(pair('hammer_on', note('a',0,0,0), note('b',120,2,2)))

    def test_fretted_hammer(self):
        self.assertTrue(pair('hammer_on', note('a',0,1,1), note('b',120,3,3)))

    def test_same_or_lower_finger_cannot_hammer(self):
        for finger in (1, 2):
            self.assertFalse(pair('hammer_on', note('a',0,1,2), note('b',120,3,finger)))

    def test_hammer_must_keep_low_finger_and_have_free_high_finger(self):
        a, b = note('a',0,1,1), note('b',120,3,3)
        self.assertFalse(pair('hammer_on', a,b,note('held',0,4,3,3)))
        self.assertFalse(pair('hammer_on', a,b,note('moved',120,4,1,3)))

    def test_pull_onto_prepared_finger(self):
        self.assertTrue(pair('pull_off', note('a',0,3,3), note('b',120,1,1)))
        self.assertTrue(pair('pull_off', note('a',0,3,3), note('b',120,0,0)))

    def test_pull_requires_free_finger_before_target(self):
        self.assertFalse(pair('pull_off', note('a',0,3,3), note('b',120,1,1),
                              note('busy',0,2,1,3,length=60)))

    def test_cannot_pull_to_open_through_barre(self):
        barre = dict(start_tick=0, end_tick=120, finger=1, fret=1, low_string=1, high_string=3)
        self.assertFalse(pair('pull_off', note('a',0,3,3), note('b',120,0,0), finger_barres=[barre]))

    def test_slide_same_finger_both_directions(self):
        for f, g in ((1,3), (4,1)):
            self.assertTrue(pair('slide', note('a',0,f,2), note('b',120,g,2)))

    def test_slide_rejects_change_of_string_finger_or_gap(self):
        for b in (note('b',120,3,1,3), note('b',120,3,2), note('b',121,3,1)):
            self.assertFalse(pair('slide', note('a',0,1,1), b))

    def test_slide_rechecks_held_span_during_motion(self):
        a, b = note('a',0,3,1), note('b',120,1,1)
        self.assertFalse(pair('slide', a,b,note('held',60,6,4,3,180)))
        self.assertTrue(pair('slide', a,b,note('held',60,5,4,3,180)))

    def test_slide_must_not_move_a_barre(self):
        barre = dict(start_tick=0, end_tick=120, finger=1, fret=1, low_string=1, high_string=3)
        self.assertFalse(pair('slide', note('a',0,1,1), note('b',120,3,1), note('held',0,1,1,1,240),
                              finger_barres=[barre]))

    def test_1h3p1(self):
        g = dict(notes=[note('a',0,1,1),note('b',120,3,3),note('c',240,1,1)])
        gestures = [dict(kind='hammer_on',from_note_id='a',to_note_id='b'),
                    dict(kind='pull_off',from_note_id='b',to_note_id='c')]
        self.assertTrue(validate(g, {}, techniques=gestures)['valid'])
        g['notes'].append(note('stolen',120,2,1,4))
        self.assertFalse(validate(g, {}, techniques=gestures)['valid'])

    def test_solve_chain_with_bound_fingers(self):
        g = dict(notes=[note('a',0,1,0),note('b',120,3,0),note('c',240,1,0)],
                 instrumental_techniques=[dict(kind='hammer_on', from_note_id='a', to_note_id='b',
                                                from_finger=1, to_finger=3),
                                          dict(kind='pull_off', from_note_id='b', to_note_id='c',
                                               from_finger=3, to_finger=1)])
        self.assertTrue(solve(g,{})['valid'])
        self.assertEqual([n['finger'] for n in g['notes']],[1,3,1])

    def test_two_pull_offs_cannot_reserve_one_finger_on_two_frets(self):
        g = dict(notes=[note('a',0,3,3), note('b',120,1,1), note('c',0,4,4,3,240),
                        note('d',240,2,1,3)])
        gestures = [dict(kind='pull_off',from_note_id='a',to_note_id='b'),
                    dict(kind='pull_off',from_note_id='c',to_note_id='d')]
        self.assertFalse(validate(g,{},techniques=gestures)['valid'])

    def test_prepress_is_recorded_for_the_entire_upper_note(self):
        g = dict(notes=[note('a',0,3,3),note('b',120,1,1)],hand_positions=[dict(tick=0,position=2)])
        gesture = dict(kind='pull_off',from_note_id='a',to_note_id='b')
        report = validate(g,{},techniques=[gesture])
        self.assertTrue(report['valid'])
        self.assertEqual(report['timeline'][0]['position'],2)
        self.assertEqual(report['timeline'][0]['fingers'][1],(2,1))

    def test_nonmonotone_seconds_clock_rejected(self):
        a, b = note('a',0,1,1), note('b',120,3,3)
        timeline = validate(dict(notes=[a,b]), {})['timeline']
        self.assertFalse(can_apply_technique(timeline, a,b,'hammer_on',clock=SimpleNamespace(seconds=lambda t: 0)))


class ContinuityTests(unittest.TestCase):
    def test_overlapping_notes_and_half_open_release(self):
        g = dict(notes=[note('held',0,2,1,4,240), note('new',120,1,1), note('free',240,4,1,1)])
        self.assertFalse(validate(g,{})['valid'])
        result = solve(g,{},scopes=[(120,240)])
        self.assertEqual(result['changed'], 1)
        self.assertEqual([n['finger'] for n in g['notes']][::2], [1,1])
        self.assertTrue(validate(g,{})['valid'])

    def test_dynamic_programming_reserves_later_locked_finger(self):
        g = dict(notes=[note('held',0,1,1,4,240), note('locked',120,2,1,locked=True)])
        report = solve(g,{})
        self.assertNotEqual(g['notes'][0]['finger'], 1)
        self.assertEqual(report['timeline'][0]['strings'][4],report['timeline'][1]['strings'][4])
        before = deepcopy(g)
        solve(g,{})
        self.assertEqual(before,g)

    def test_unplayable_locked_pair_rolls_back(self):
        g = dict(notes=[note('a',0,1,1),note('b',0,2,1,3)], manual_locked_note_ids=['a','b'])
        before = deepcopy(g)
        with self.assertRaises(ValueError):
            solve(g,{})
        self.assertEqual(g,before)

    def test_same_fret_requires_actual_barre(self):
        g = dict(notes=[note('a',0,1,1,3),note('b',0,1,1,1)])
        self.assertFalse(validate(g,{})['valid'])
        g['finger_barres'] = [dict(start_tick=0,end_tick=120,fret=1,finger=1,low_string=1,high_string=3)]
        self.assertTrue(validate(g,{})['valid'])
        g['notes'].append(note('open',60,0,0))
        self.assertFalse(validate(g,{})['valid'])

    def test_approved_d_grip_uses_its_suggested_barre(self):
        g = dict(notes=[note('a',0,2,3,1),note('b',0,3,4,2),note('c',0,2,1,3)],
                 fingering_diagrams=[dict(start_tick=0,end_tick=120,shape_name='D',
                                          frets={'4':0,'3':2,'2':3,'1':2})])
        result = solve(g,{})
        self.assertEqual([n['finger'] for n in g['notes']], [1,2,1])
        self.assertEqual(result['timeline'][0]['fingers'][1], (2,1,3))

    @unittest.skipUnless(BINDINGS.is_file(), '本机发行清单未安装')
    def test_twenty_instrumental_scores_in_memory(self):
        sources = library()
        self.assertEqual(len(sources),20)
        attacks = conflicts = changes = checked = old_conflicts = 0
        for folder in sources:
            with self.subTest(source=folder.name):
                p = json.loads((folder/'prepared/project.json').read_bytes())
                g, voice = p['arrangements']['guitar'], p['accepted_vocal_project']
                original = deepcopy(g['notes'])
                ids = {n['id'] for n in original if n.get('instrumental_arrangement_v2')}
                self.assertTrue(ids)
                held = []
                onset = lambda n: n['start_tick']
                for tick, group in groupby(sorted(original, key=onset), key=onset):
                    held = [n for n in held if n['end_tick'] > tick] + list(group)
                    if all(n['id'] in ids for n in held):
                        old_conflicts += int(any(len({n['fret'] for n in held if n['fret'] and n.get('finger')==f})>1
                                                 for f in (1,2,3,4)))
                result = solve(g,voice,scopes=ids)
                checked += result['checked_notes']
                changes += result['changed']
                for before, after in zip(original, g['notes'], strict=True):
                    if before['id'] in ids:
                        before['finger'] = after['finger']
                    self.assertEqual(before, after)
                report = validate(g,voice,scopes=ids)
                self.assertTrue(report['valid'],report['errors'])
                for state in report['timeline']:
                    occupied = list(state['strings'].values())
                    if not any(n['start_tick'] == state['start_tick'] for n in occupied):
                        continue
                    attacks += 1
                    for finger in (1,2,3,4):
                        conflicts += int(len({n['fret'] for n in occupied if n['finger']==finger}) > 1)
        self.assertEqual(conflicts,0)
        print(f'连续指法曲库 {len(sources)} 首，器乐音 {checked}，起音时刻 {attacks}，修正指号 {changes}，原纯器乐同指异品 {old_conflicts}，现存 {conflicts}')
