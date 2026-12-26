"""Stage 2 的谱面、动作、重放和两种声音投影。实曲只读，导出使用临时目录。"""
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET

import numpy as np
import soundfile as sf

from accompaniment_analysis import CHORD_TYPES, SongClock
from accompaniment_export import _synthesis_buffer, synthesize, write_midi
from approved_guitar_grips import approved
from default_guitar_patterns import CONFIG, load_patterns, METERS, TIMA
from default_guitar_realization import apply_default_right_hand, realize_bar, sweep_strings, half_bar_strings
from default_guitar_song_plan import _choose, _phrases
from export_timing_revision import draw_tab_rhythm, write_meter_events, NS
from frozen_phrase_reading import _printed_keys
from guitar_grip_library import fret_map
from guitar_pattern_performance import performance_notes, draw_action_marks, strum_sustain_spans
from guitar_performance_actions import validate_effective_bindings, display_layers, performance_measure_signature
from guitar_rhythm_beams import verified_attack_durations, verify_action_rhythm
from shared_original_picking import apply_first_pass
from test_guitar_finger_continuity import BINDINGS, library
from test_instrumental_rhythm_v2 import score, note, groups_of
from test_score_audio_delivery import project_with
import score_audio_delivery as audio

with patch.object(sys, 'path', [str(Path(__file__).resolve().parents[1]/'HTML'),*sys.path]):
    from printing.performance import row_svg
    from printing import jobs

FULL = 'D_STRUM_4_4_POP16_FULL'
FOLK = 'D_STRUM_4_4_FOLK8'
ARP = 'D_ARP_4_4_53231323'
PATTERNS, DIGEST = load_patterns()
GRIPS = [r for shapes in approved().values() for r in shapes.values()]
POP = [(0,'DA',480),(480,'DA',240),(720,'DA',120),(840,'UH',120),
       (960,'DA',120),(1080,'UH',120),(1200,'DA',240),(1440,'DA',240),
       (1680,'DA',120),(1800,'UH',120)]


def event(grip,a,z):
    return dict(at=a,end_at=z,grip_id=grip['id'],shape_name=grip['和弦名'],chord_id=f'c{a}',
                capo=0,frets=fret_map(grip),root_pc=grip['root_pc'],quality=grip['quality'])


def realize(key=FULL, cuts=(), names=('C','G','D','Am'), length=None, pickup=False):
    pattern = PATTERNS[key]
    length = length or sum(t for _,t in pattern.steps)
    bounds = [0,*cuts,length]
    row = dict(start_tick=0,end_tick=length,meter=pattern.meter,measure=1,dynamic='mf',
               local_grip_fallback=False,pickup=pickup)
    segments = [(a,z,event(next(g for g in GRIPS if g['和弦名']==name),a,z))
                for a,z,name in zip(bounds,bounds[1:],names)]
    actions,notes = realize_bar(row,segments,pattern)
    return dict(notes=notes,instrument='guitar',default_pattern_actions=actions,
                attack_events=[e for e in actions if e['note_ids']])


def both_paths(track,meter):
    end = 1920*meter[0]//meter[1]
    bar = dict(number=1,start_tick=0,end_tick=end,meter=meter)
    ordinary = ET.Element(NS+'svg')
    draw_tab_rhythm(ordinary,track,bar,groups_of(track),lambda t:20+t/4,verified_attack_durations(track))
    draw_action_marks(ordinary,track,0,end,lambda t:20+t/4)
    events,_ = display_layers(track['default_pattern_actions'],[],0,end)
    notes = [dict(at=n['start_tick'],length=n['end_tick']-n['start_tick'],string=n['string'],fret=n['fret'])
             for n in track['notes']]
    form = dict(measures=[dict(notes=notes,actions=events,grips=[],editable=True)],
                _strum_spans={0:[(s['start_tick'],s['end_tick']) for s in strum_sustain_spans(track,0,end)]})
    svg = row_svg(dict(starts=[0],length=1,name=''),0,1,form,[bar],[SimpleNamespace(sung=False)],
                  [[]],[0],([],.25,6.,0.),3.,[0.,0.],[{}],520.,520.,SimpleNamespace(draw=lambda *a:''),0)
    result = (ordinary,ET.fromstring(svg))
    for root in result:
        verify_action_rhythm((e.attrib for e in root.iter(NS+'line')),[bar],track)
    return result


class PatternTests(unittest.TestCase):
    def test_catalogues_are_independent(self):
        manual = CONFIG.with_name('guitar_pattern_choices.json').read_bytes().replace(b'\r\n', b'\n')
        self.assertEqual(sha256(manual).hexdigest(),'713dc9beba771f6234597ecc438e74ecb57444750e5b08a71285df2d04d7511a')
        choices = json.loads(manual)['patterns']
        self.assertEqual(len(choices),55)
        self.assertEqual(next(p['name'] for p in choices if p['id']=='S17'),'反拍上扫留白')
        self.assertEqual(len(PATTERNS),17)
        self.assertEqual(sha256(CONFIG.read_bytes()).hexdigest(),DIGEST)
        self.assertEqual({p.meter for p in PATTERNS.values()},METERS)
        self.assertEqual(TIMA,{6:'T',5:'T',4:'T',3:'I',2:'M',1:'A'})
        self.assertEqual([t for t,_ in PATTERNS[ARP].steps],list('B3231323'))
        for p in PATTERNS.values():
            n,d = map(int,p.meter.split('/'))
            self.assertEqual(sum(t for _,t in p.steps),n*1920//d)
            self.assertNotIn('X',dict(p.steps))
        self.assertEqual(jobs.DEFAULT_RIGHT_HAND_VERSION,2)
        self.assertEqual(len(jobs.print_code_digest()),64)

    def test_bad_library_rejected(self):
        with TemporaryDirectory() as folder:
            path = Path(folder)/'bad.json'
            for bad in (['X',240],['B',120],['4+5',240]):
                doc = json.loads(CONFIG.read_bytes())
                doc['patterns'][0]['steps'][1] = bad
                path.write_text(json.dumps(doc),'utf8')
                with self.assertRaises(ValueError):
                    load_patterns(path)

    def test_speed_and_acoustic_conditions(self):
        flow = PATTERNS['D_ARP_4_4_BALLAD_16']
        self.assertFalse(flow.suitable(74))
        self.assertFalse(flow.suitable(74.1,True))
        self.assertTrue(flow.suitable(74,True))
        for bpm in (125,125.1,165):
            self.assertEqual(PATTERNS['D_ARP_3_4_WALTZ4'].suitable(bpm),bpm>125)
            self.assertEqual(PATTERNS['D_ARP_3_4_WALTZ8'].suitable(bpm),bpm<=125)
        self.assertFalse(PATTERNS[FULL].suitable(110))

    def test_ten_attacks_keep_phase_through_changes(self):
        for cuts in ((),(960,),(1440,),(480,960),(960,1440),(480,1440),(720,840,960)):
            g = realize(cuts=cuts)
            acts = g['default_pattern_actions']
            self.assertEqual([(a['start_tick'],a['token'],a['action_span_ticks']) for a in acts],POP)
            self.assertEqual(sum(e['action_span_ticks'] for e in acts),1920)
            self.assertEqual(len(g['attack_events']),10)
            for n in g['notes']:
                self.assertFalse(any(n['start_tick']<cut<n['end_tick'] for cut in cuts))
                self.assertGreaterEqual(n['end_tick']-n['start_tick'],120)
                self.assertEqual(n['chord_id'],'c'+str(max(c for c in (0,*cuts) if c<=n['start_tick'])))
            self.assertTrue(validate_effective_bindings(g)['valid'])
            self.assertEqual(len(performance_notes(g)),len(g['notes']))

    def test_air_becomes_a_downstroke_at_chord_change(self):
        for key in (FOLK,'D_STRUM_4_4_POP16_SYNC'):
            for cuts in ((),(960,)):
                g = realize(key,cuts)
                e = next(e for e in g['default_pattern_actions'] if e['start_tick']==960)
                self.assertEqual(e['token'],'DA' if cuts else 'air')
                self.assertEqual(bool(e['note_ids']),bool(cuts))
                self.assertTrue(all(a['note_ids'] for a in g['attack_events']))

    def test_pickups_and_tail_do_not_overrun(self):
        for n in (120,360,480,720,960,1320,1780):
            for pickup in (False,True):
                g = realize(length=n,pickup=pickup)
                performance_notes(g)
                for x in g['notes']:
                    self.assertLessEqual(x['end_tick'],n)
                    self.assertGreaterEqual(x['end_tick']-x['start_tick'],120)

    def test_muted_gaps_and_fallback(self):
        for frets,down,up in [([-1,2,3,2,3,-1],[5,4,3,2],[2,3,4]),
                               ([-1,0,0,-1,3,0],[5,4],[1,2])]:
            grip = next(r for r in GRIPS if r['frets_6_to_1']==frets)
            self.assertEqual(sweep_strings(fret_map(grip),'DA'),down)
            self.assertEqual(sweep_strings(fret_map(grip),'UH'),up)
        self.assertEqual(sweep_strings({6:1,4:0,1:2},'DA'),[])
        self.assertEqual(sweep_strings({6:1,4:0,1:2},'UH'),[])
        fallback = 0
        for grip in GRIPS:
            row = dict(measure=1,start_tick=0,end_tick=1920,meter='4/4',dynamic='f',pickup=False,
                       local_grip_fallback=False)
            actions,ns = realize_bar(row,[(0,1920,event(grip,0,1920))],PATTERNS[FULL])
            fallback += int(row['local_grip_fallback'])
            for a in actions:
                strings = a['strings']
                self.assertTrue(set(strings)<=fret_map(grip).keys())
                if a['kind']=='strum':
                    self.assertEqual(max(strings)-min(strings),len(strings)-1)
                else:
                    self.assertTrue(a['local_grip_fallback'])
            performance_notes(dict(notes=ns,default_pattern_actions=actions))
        self.assertEqual(len(GRIPS),132)
        self.assertGreater(fallback,0)

    @unittest.skipUnless(BINDINGS.is_file(),'缺本机发行清单')
    def test_940_half_bar_grips(self):
        checked = suspended = 0
        for folder in library():
            p = json.loads((folder/'prepared/project.json').read_bytes())
            vocal = [s for s in p['shared_analysis']['sections'] if s['kind']=='vocal']
            for m in p['harmony_v2']['measures']:
                a,z = m['start_tick'],m['end_tick']
                if (m['meter']!='4/4' or z-a!=1920 or len(m['events'])!=2 or
                        not any(s['start_tick']<=a<z<=s['end_tick'] for s in vocal) or
                        any(e['end_at']-e['at']!=960 for e in m['events'])):
                    continue
                row = dict(measure=m['play_measure'],start_tick=a,end_tick=z,meter='4/4',
                           dynamic='mp',pickup=False,local_grip_fallback=False)
                segments = [(a+e['at'],a+e['end_at'],e) for e in m['events']]
                _,notes = realize_bar(row,segments,PATTERNS[ARP])
                for start,end,e in segments:
                    group = [n for n in notes if start<=n['start_tick']<end]
                    self.assertEqual([n['start_tick']-start for n in group],[0,240,480,720])
                    self.assertEqual([n['string'] for n in group],half_bar_strings(e,{int(s):f for s,f in e['frets'].items()}))
                    self.assertEqual(group[0]['pitch_midi']%12,e['bass_pc'])
                    self.assertIn(CHORD_TYPES[e['quality']][1],{(n['pitch_midi']-e['root_pc'])%12 for n in group})
                    checked += 1
                    suspended += 'sus' in e['quality']
        self.assertEqual((checked,suspended),(940,27))
        print(f'双和弦小节试弹 {checked} 个半小节，三音 {checked-suspended} 个，挂留音 {suspended} 个')


class ArrangementTests(unittest.TestCase):
    def test_editor_redirects_default_backlinks_and_keeps_silent_actions(self):
        from printed_guitar_baseline import _rebuild_bindings
        g = realize(FOLK)
        g['readable_harmony'] = [dict(id='c0',start_tick=0,end_tick=1920)]
        notes = deepcopy(g['notes'])
        row = dict(printed_measure=1,start=0,end=1920,notes=[dict(at=n['start_tick']) for n in notes])
        _rebuild_bindings(g,[row],notes)
        self.assertEqual(len(g['default_pattern_actions']),7)
        self.assertEqual(len(g['attack_events']),6)
        self.assertEqual(notes[0]['default_action_id'],g['default_pattern_actions'][0]['id'])
        notes[0]['default_action_id']='old'
        with self.assertRaises(ValueError):
            validate_effective_bindings(g)

    def test_no_strum_without_drum_and_clear_progression(self):
        def generate(drums,blocks):
            p = score([note(i*1920,section='vocal',finger=0) for i in range(16)],count=16,kind='vocal')
            s = p['shared_analysis']
            v = p['accepted_vocal_project']
            v['timing']['steady_tempo_bpm']=96
            s.update(harmony_windows=[],measure_textures=[])
            for i in range(16):
                t = i*1920
                loud = i>=8
                s['measure_textures'].append(dict(start_tick=t,kind='block' if blocks else 'arpeggio'))
                s['harmony_windows'].append(dict(start_tick=t,harmonic_rms=.17 if loud else .06,
                    accompaniment_rms=.22 if loud else .06,drum_ratio=.4 if drums and loud else 0.,
                    drum_rms=.13 if drums and loud else 0.))
                v['quantized_notes'].append(dict(start_tick=t,pitch_midi=70 if loud else 60))
            return apply_default_right_hand(p)
        self.assertEqual(generate(False,True)['strum_bar_count'],0)
        self.assertEqual(generate(True,False)['strum_bar_count'],0)
        plan = generate(True,True)
        self.assertEqual(plan['strum_bar_count'],8)
        self.assertEqual(plan['macro_switches'],1)
        self.assertEqual(plan['main_patterns'][-1],FULL)

    def test_pickup_silent_hold_and_following_sweep_are_distinct(self):
        track = realize(FOLK)
        next(e for e in track['default_pattern_actions'] if e['kind']=='air')['kind']='hold'
        for root in both_paths(track,[4,4]):
            spans = [(e.get('data-sustain-start'),e.get('data-sustain-end')) for e in root.iter()
                     if e.get('class')=='right-hand-sustain-group']
            self.assertEqual(spans,[('960','1200')])
        self.assertNotIn(960,groups_of(track))

    def test_boundaries_and_locked_plucks_are_untouched(self):
        notes = [note(i*1920,section='vocal',finger=0) for i in range(10)]
        notes[0]['section']='intro'
        notes[1]['melody_accent']=True
        notes[2]['locked']=True
        notes[3]['reviewed_pluck_id']='review'
        notes[4]['role']='instrumental_melody'
        notes[5]['selection_action_id']='manual'
        notes[7]['section']='interlude'
        notes[9]['section']='outro'
        p = score(notes,count=10,kind='vocal')
        p['harmony_v2']['measures'][6]['events']=[]
        g = p['arrangements']['guitar']
        g['selected_pattern_actions']=[dict(id='manual',kind='pluck',start_tick=9600,strings=[3],
                                             note_ids=[notes[5]['id']],action_span_ticks=120)]
        original=deepcopy(notes)
        chords=deepcopy(p['harmony_v2'])
        plan=apply_default_right_hand(p)
        self.assertEqual(p['harmony_v2'],chords)
        self.assertEqual([b['measure'] for b in plan['bar_assignments']],[9])
        self.assertEqual([n for n in g['notes'] if not n.get('default_action_id')],original[:8]+original[9:])
        self.assertTrue(validate_effective_bindings(g)['valid'])

    def test_macro_runs_accumulate_across_gaps_and_do_not_follow_noise(self):
        bars = [dict(measure=n,full=True) for n in [1,2,4,5,7,8,10,11]]
        self.assertEqual([len(x) for x in _phrases(bars)],[4,4])
        def section(high):
            return dict(family='chorus' if high else 'verse',full_bars=2,energy='high' if high else 'low',
                        drum_ratio=.35 if high else 0,sixteenth_flow=False,energy_score=.9 if high else .05,
                        strum_allowed=high,syncopation=0)
        sections = [section(x) for x in ([False,False,True,True]*6)]
        result = _choose(sections,'4/4',92,PATTERNS)
        self.assertEqual(result,_choose(sections,'4/4',92,PATTERNS))
        self.assertLessEqual(sum(a!=b for a,b in zip(result,result[1:])),3)
        self.assertLessEqual(len(set(result)),2)
        self.assertIn(FULL,result)
        self.assertTrue(all(not PATTERNS[key].strum or sec['strum_allowed'] for key,sec in zip(result,sections)))

    def test_both_print_paths_keep_the_same_stems_and_beams(self):
        for key,meter,cuts in [(FULL,[4,4],(960,)),('D_STRUM_4_8_8',[4,8],()),
                               ('D_STRUM_6_8_FLOW',[6,8],()),(FOLK,[4,4],())]:
            track = realize(key,cuts)
            def read(root):
                lines = list(root.iter(NS+'line'))
                return ([(int(l.get('data-rhythm-tick')),int(l.get('data-rhythm-duration')))
                         for l in lines if l.get('data-rhythm-tick') is not None],
                        [(int(l.get('data-beam-level')),int(l.get('data-beam-from')),l.get('data-beam-to'))
                         for l in lines if l.get('data-beam-from') is not None])
            plain,form = both_paths(track,meter)
            stems,beams = read(plain)
            self.assertEqual((stems,beams),read(form))
            if key==FULL:
                self.assertEqual([(t,int(u)) for level,t,u in beams if level==1],
                                 [(720,840),(960,1080),(1680,1800)])
                self.assertEqual(stems,[(t,d) for t,k,d in POP])
            if meter==[4,8]:
                self.assertEqual(stems,[(0,480),(480,240),(720,240)])
                self.assertEqual(len(track['attack_events']),3)
            if meter==[6,8]:
                self.assertEqual(stems,[(0,720),(720,480),(1200,240)])
            for root in (plain,form):
                self.assertFalse(any(e.get('data-held-note-id') or e.get('data-sustain-note-id')
                                     for e in root.iter()))
                self.assertFalse(any(e.get('stroke-width')=='.65' and e.get('y1')==e.get('y2')
                                     for e in root.iter(NS+'line')))
                self.assertEqual(len([e for e in root.iter() if e.get('class')=='right-hand-sustain-group']),
                                 int(key!=FULL and meter!=[4,8]))

    def test_repeat_compares_both_actions_and_techniques(self):
        p = score([],count=16,kind='vocal')
        g = p['arrangements']['guitar']
        bars = p['accepted_vocal_project']['timing']['measure_timeline']
        rows = [dict(notes=[],grips=[]) for b in bars]
        groups = [dict(starts=[0,8],length=8)]
        for second,expected in [(ARP,1),(FULL,0)]:
            g.update(notes=[],default_pattern_actions=[])
            for i in range(16):
                track = realize(ARP if i<8 else second)
                for n in track['notes']:
                    g['notes'].append(dict(n,id=f"{i}-{n['id']}",start_tick=n['start_tick']+1920*i,
                                           end_tick=n['end_tick']+1920*i))
                for e in track['default_pattern_actions']:
                    g['default_pattern_actions'].append(dict(e,id=f"{i}-{e['id']}",start_tick=e['start_tick']+1920*i,
                                                               note_ids=[f'{i}-{k}' for k in e['note_ids']]))
            printed,_,_ = apply_first_pass(deepcopy(rows),bars,groups,printed_keys=_printed_keys(p,bars))
            self.assertEqual(len(printed),expected)
            self.assertEqual(performance_measure_signature(p,bars[0])==performance_measure_signature(p,bars[8]),
                             bool(expected))
        from test_guitar_performance_actions import fixture
        p,g,bars = fixture()
        self.assertEqual(_printed_keys(p,bars)[0],_printed_keys(p,bars)[1])
        g['instrumental_techniques'].pop()
        self.assertNotEqual(*_printed_keys(p,bars))

    def test_new_delivery_requires_independently_recomputed_fields(self):
        from harmonic_drum_adaptive import refresh_shared
        from instrumental_finalization_v2 import (finish_generated_guitar, replay_final_project,
            PERFORMANCE_FIELDS, _performance_digest)
        from test_harmonic_drum_adaptive import source_project
        with TemporaryDirectory() as directory:
            folder = Path(directory).resolve()
            p,_,cache = source_project(folder)
            v,s = p['accepted_vocal_project'],p['shared_analysis']
            s['sections'][0].update(end_tick=960,end_seconds=1.)
            s['sections'].append(dict(kind='vocal',start_tick=960,start_seconds=1.,end_tick=1920,end_seconds=2.))
            p['arrangements']['guitar']['notes']=[note(960,section='vocal',finger=0)]
            p['shared_analysis']=refresh_shared(s,v,(cache.parent,))
            finish_generated_guitar(p,folder,folder,voice_policy_version='3.2')
            guitar = p['arrangements']['guitar']
            self.assertEqual(guitar['default_right_hand_plan']['version'],2)
            self.assertTrue(guitar['default_pattern_actions'])
            def replay(g):
                return replay_final_project(p['shared_analysis'],p['accepted_vocal_project'],g)[1]
            with patch('instrumental_arrangement_v2.build_entry_gate',side_effect=AssertionError('online')), \
                 patch('instrumental_arrangement_v2.extract_melody',side_effect=AssertionError('online')):
                self.assertTrue(replay(guitar)['instrumental_arrangement_replayed'])
                for key in PERFORMANCE_FIELDS:
                    with self.subTest(key=key):
                        bad = deepcopy(guitar)
                        if key in bad:
                            del bad[key]
                        else:
                            bad[key]='forged'
                        with self.assertRaises(ValueError):
                            replay(bad)
                        bad = deepcopy(guitar)
                        binding = bad['instrumental_voice_replay']
                        protocol = binding['performance_protocol']
                        bad[key] = protocol['fields'][key] = 'forged'
                        protocol['digest'] = _performance_digest(binding,protocol['fields'])
                        with self.assertRaises(ValueError):
                            replay(bad)

    def test_dynamic_layers_and_identical_waveforms(self):
        for role,kind,direction in [('harmony','pluck',None),('bass','pluck',None),('harmony','pinch',None),
                                    ('harmony','strum','down'),('harmony','strum','up')]:
            levels = [audio._velocity(dict(role=role),'vocal',dict(kind=kind,direction=direction,dynamic=d))
                      for d in ('p','mp','mf','f')]
            self.assertEqual(levels,sorted(set(levels)))
            self.assertLess(max(levels),106)
        g = realize()
        p = project_with(g['notes'])
        p['shared_analysis']['sections']=[dict(kind='vocal',start_tick=0,end_tick=5280)]
        p['arrangements']['guitar']=g
        track,voice,bars = audio.delivery_parts(p)
        clock = SongClock(voice)
        first = track['notes'][0]
        self.assertEqual(first['start_tick'],0)
        self.assertEqual(track['notes'][1]['start_tick'],4)
        self.assertGreater(first['velocity'],next(n['velocity'] for n in track['notes'] if n['start_tick']==480))
        self.assertGreater(next(n['velocity'] for n in track['notes'] if n['start_tick']==480),
                           next(n['velocity'] for n in track['notes'] if n['start_tick']==840))
        samples,_ = _synthesis_buffer(g,voice,audio.SAMPLE_RATE)
        official = audio.synthesize_guitar_samples(track['notes'],clock,len(samples),[])
        np.testing.assert_allclose(official[:,0],samples*(.88/float(np.abs(samples).max())),atol=1e-6)
        self.assertLess(np.abs(official).max(),1.)
        with TemporaryDirectory() as directory:
            midi = Path(directory)/'guitar.mid'
            write_midi(midi,track,voice)
            write_meter_events(midi,bars)
            self.assertEqual(audio.validate_delivery_midi(midi,track,voice,bars)['note_count'],len(g['notes']))
            wav = Path(directory)/'preview.wav'
            synthesize(wav,g,voice,audio.SAMPLE_RATE)
            data,_ = sf.read(wav)
            np.testing.assert_allclose(data,official[:,0],atol=.00004)


if __name__ == '__main__':
    unittest.main()
