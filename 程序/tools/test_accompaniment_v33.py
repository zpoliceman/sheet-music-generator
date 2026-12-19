"""三拍子伴奏升级的合成边界和可选离线实曲重放。"""
import gzip
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from accompaniment_analysis import SongClock
from accompaniment_policy import KEY
from harmony_v2_guitar import _digest
from instrumental_arrangement_v2 import _voice_policy, _read_bound_evidence
from instrumental_fingerstyle_v2 import add_texture, reconcile_section_handover, solve_texture
from test_instrumental_rhythm_v2 import score
from test_instrumental_v2_texture import interval, chord
import piano_v2_arrange as piano
from piano_v2_stage import _pack_source, unpack
from piano_v2_delivery import physical
from test_piano_v2_arrange import fixture, intro


class Policy(unittest.TestCase):
    def test_legacy_digest_before_upgrade(self):
        self.assertEqual(_voice_policy({}), dict(voice_policy_version='3.1', drums_available=False, drums=None))
        policy = _voice_policy({}, version='3.2')
        self.assertNotIn(KEY, policy)
        e = dict(input_binding_digest='x', gate={}, melody={}, digest=_digest(['x', {}, {}, policy]), **policy)
        _, _, new = _read_bound_evidence(e, 'x', accompaniment_policy_version='3.3')
        self.assertEqual(new[KEY], '3.3')
        self.assertNotIn(KEY, e)
        for value in (None, '3.4'):
            with self.assertRaises(ValueError):
                _read_bound_evidence(dict(e, **{KEY:value}), 'x')
        with self.assertRaisesRegex(ValueError, '摘要'):
            _read_bound_evidence(dict(e, gate={'bad':1}), 'x', accompaniment_policy_version='3.3')
        with self.assertRaises(ValueError):
            _voice_policy({}, accompaniment_policy_version='3.3')

    def test_upgrade_replay(self):
        from instrumental_finalization_v2 import replay_final_project
        from instrumental_rhythm_v2 import prepare_default_instrumentals
        from guitar_variable_repeat import measure_timeline
        from guitar_song_form import source_digest
        source = os.environ.get('SMG_TEST_BOUND_PROJECT')
        if not source:
            self.skipTest('可选实曲测试需要 SMG_TEST_BOUND_PROJECT')
        p = json.load(gzip.open(source))
        old = p['arrangements']['guitar']
        before = old['instrumental_voice_replay']
        with patch('instrumental_arrangement_v2.plan_positions', side_effect=AssertionError):
            prepare_default_instrumentals(p, source_dir=None, accompaniment_policy_version='3.3')
            g = p['arrangements']['guitar']
            after = g['instrumental_voice_replay']
            self.assertEqual(before['sha256'], after['sha256'])
            self.assertNotEqual(before['performance_protocol']['digest'], after['performance_protocol']['digest'])
            self.assertEqual(g['instrumental_techniques'], old['instrumental_techniques'])
            self.assertEqual(after['instrumental_evidence'][KEY], '3.3')
            if p.get('guitar_performance_edition'):
                self.assertEqual(p['guitar_performance_edition']['source'], source_digest(p))
            a, _ = replay_final_project(p['shared_analysis'], p['accepted_vocal_project'], g)
            self.assertEqual(a['arrangements']['guitar']['notes'], g['notes'])
            self.assertEqual(measure_timeline(a), measure_timeline(p))


class Guitar(unittest.TestCase):
    def plan(self, sid='i', status='analyzed_active', blocked=None, target=False, pure=False):
        doc = score([], meter=(3,4), count=2)
        voice = doc['accepted_vocal_project']
        g = doc['arrangements']['guitar']
        c = SongClock(voice)
        if target:
            g['instrumental_techniques'] = [dict(target_tick=480)]
        section = dict(interval(0,2880), kind='intro', section_status=status)
        gate = dict(texture_onset_intervals=[section])
        if blocked:
            gate[blocked] = [interval(480,960)]
        context = dict(ir=dict(sections=[section], stream_meta={'i':dict(mode='sparse_pad')}),
                       gate=gate, pure=[section] if pure else [], changes={})
        return add_texture(g, voice['timing']['measure_timeline'], [], [], [section], [chord(0,2880)],
                           [dict(tick=0,position=1)], c, {}, activity=[interval(0,365)],
                           bass_voice=[dict(section_id=sid, start_seconds=c.seconds(480), pitch_midi=36)],
                           enhancement=context)

    def test_two_phase_and_owner(self):
        notes = self.plan()
        self.assertEqual([(n['start_tick'], n['end_tick']) for n in notes if n['role']=='bass'],
                         [(0,480),(480,1440),(1440,2880)])
        notes = self.plan('another')
        self.assertEqual(notes[0]['end_tick'],1440)
        self.assertEqual([n['start_tick'] for n in notes],list(range(0,2880,480)))

    def test_excluded(self):
        for key in ('lead_opened_intervals','rest_intervals','ringout_intervals'):
            self.assertFalse(any(n['start_tick']<=480<n['end_tick'] for n in self.plan(blocked=key)))
        self.assertNotIn(480,[n['start_tick'] for n in self.plan(target=True)])
        for kwargs in (dict(pure=True),dict(status='analyzed_empty'),dict(status='no_evidence')):
            self.assertEqual(len(self.plan(**kwargs)),1)

    def test_handover(self):
        bar = dict(start_tick=0,end_tick=1440,meter=[3,4])
        self.assertEqual(reconcile_section_handover(bar, interval(0,466), [], 480),360)
        self.assertIsNone(reconcile_section_handover(bar, interval(0,466),[interval(240,360)],480))

    def test_local_backoff(self):
        lead = dict(id='mel',start_tick=0,end_tick=720)
        bass = dict(id='b',start_tick=0,end_tick=960)
        weak = dict(id='w',start_tick=480,end_tick=600,string=3,velocity=50)
        g = dict(notes=[lead,bass,weak])
        changes = {0:dict(old={'b':480},new={'w':(False,[dict(string=2)])},end=1440)}
        attempts = []
        def solve(g, voice, scopes):
            attempts.append((bass['end_tick'],weak['string']))
            if weak in g['notes']:
                raise ValueError('冲突 480')
        solve_texture(g,{}, {'b','w'},changes,solve)
        self.assertEqual(attempts,[(960,3),(480,3),(480,2),(480,2)])
        self.assertEqual(g['notes'],[lead,bass])


def source(bpm=100, progression=None):
    s = fixture(meter=(3,4), bpm=bpm, progression=progression)
    intro(s)['section_status']='analyzed_active'
    s.binding['mode']='test'
    s.binding[KEY]=s.instrumental_arrangement_v2[KEY]='3.3'
    return s


class Piano(unittest.TestCase):
    def test_lead_window_blocks_attacks_but_preserves_written_bass(self):
        from test_piano_v2_arrange import span
        s = source()
        s.gate['lead_opened_intervals'] = [span(s, 410, 1010)]
        a = piano.arrange_piano_v2(s)
        left = [n for n in a.notes if n['hand'] == 'left']
        self.assertEqual([(n['on_tick'], n['written_end_tick']) for n in left], [(0, 1440)])
        self.assertEqual(physical(s, a)['gate_errors'], 0)

    def test_off_grid_section_end_retains_quarter_note(self):
        from piano_v2_notation import written_values
        s = source()
        s.sections[0].update(end_tick=466, end_seconds=s.clock.seconds(466))
        a = piano.arrange_piano_v2(s)
        bass = next(n for n in a.notes if n['hand'] == 'left' and n['on_tick'] == 0)
        self.assertEqual(bass['written_end_tick'], 466)
        self.assertEqual(list(written_values(0, bass['written_end_tick'], 0, 480)),
                         [(0, 466, 'quarter', 0)])

    def test_waltz(self):
        for bpm,expected in [(100,[(0,'B'),(480,'F'),(960,'O')]),(150,[(0,'B'),(960,'F')])]:
            s=source(bpm)
            a=piano.arrange_piano_v2(s)
            self.assertFalse(a.form_plan['bar_assignments'][0]['full'])
            self.assertEqual([(n['on_tick'],n['waltz']) for n in a.notes],expected)
            self.assertEqual(physical(s,a)['mud'],0)
            self.assertTrue(all(n['pitch_midi']>a.notes[0]['pitch_midi'] for n in a.notes[1:]))

    def test_split_inversion_and_late_slot(self):
        s=source(progression=[(0,960,0,'m',3),(960,1440,3,'7',3)])
        a=piano.arrange_piano_v2(s)
        self.assertEqual([n['waltz'] for n in a.notes],['B','F','B'])
        self.assertEqual([n['pitch_midi']%12 for n in a.notes if n['strong']],[3,3])
        s=source()
        s.gate['texture_onset_intervals']=[dict(s.sections[0],start_tick=120)]
        self.assertEqual([n['on_tick'] for n in piano.arrange_piano_v2(s).notes],[120])

    def test_interval_over_whole_key_hold(self):
        c=source().chords[0]
        r=dict(hand='right',on_tick=600,key_up_tick=720,pitch_midi=55)
        self.assertTrue(all(48<p<=52 for p in piano._motion_pitches(c,48,'O',[r],480,960)))
        self.assertNotIn(48,piano._motion_pitches(c,48,'O',[],480,960))

    def test_rebuild_rearticulates(self):
        s=source()
        ns,plan,_=piano.build_candidates(s)
        bands=piano._pedal_chords(s,plan['bar_assignments'])
        for size,ends in ((2,[960,1440]),(1,[1440])):
            trial=piano._rebuild_motion(ns,1,size,{c['chord_id']:c for c in s.chords},s)
            self.assertEqual([n['written_end_tick'] for n in trial],ends)
            err,(played,_,_)=piano._waltz_trial(s,trial,bands,[],[])
            self.assertIsNone(err)
            self.assertGreater(played[0]['key_up_tick'],480)

    def test_finite_repair_and_pack(self):
        s=source()
        trial=piano._waltz_trial
        calls=[]
        def reject_three(source, work, *args):
            calls.append(len(work))
            result=trial(source,work,*args)
            if len(work)==3:
                return dict(tick=480,hand='left',code='LOW_INTERVAL'),None
            return result
        with patch.object(piano,'_waltz_trial',reject_three):
            a=piano.arrange_piano_v2(s)
        self.assertLess(len(calls),20)
        self.assertEqual(len(a.notes),2)
        self.assertEqual(physical(s,a)['mud'],0)
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/'a.gz'
            path.write_bytes(_pack_source(s,a.to_dict(),{},'test'))
            self.assertEqual(unpack(path)[0].binding[KEY],'3.3')
            a.binding.clear()
            with self.assertRaises(ValueError):
                _pack_source(s,a.to_dict(),{},'test')
