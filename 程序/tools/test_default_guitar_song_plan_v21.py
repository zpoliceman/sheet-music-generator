"""局部切分、完整小节防抖、力度层和实际换和弦后的模板律动。"""
from copy import deepcopy
import unittest

import default_guitar_song_plan as legacy
from default_guitar_song_plan_v21 import plan_song, recognition_config_digest
from default_guitar_realization import _windows, realize_bar, sweep_attacks
from test_vocal_guitar_strum_evidence import LIBRARY, DIGEST, FOLK, chords, packed, planned, song

ARP = 'D_ARP_4_4_53231323'
FULL = 'D_STRUM_4_4_POP16_FULL'
SYNC = 'D_STRUM_4_4_POP16_SYNC'
ROCK = 'D_STRUM_4_4_ROCK8'
FULL_TICKS = [t for t,k,_ in LIBRARY[FULL].slots(1920) if k in ('DA','UH')]


def partial_match(p, indices, triads=6):
    # C 和弦下十次起音各五个音。前六次各中三个和弦音，后四次各中两个，共 26/50。
    return (chords(p,indices,pitches=(48,52,55,58,62),offsets=FULL_TICKS[:triads])
            + chords(p,indices,pitches=(48,52,54,58,62),offsets=FULL_TICKS[triads:]))


def interlude(p,start,end):
    total = p['accepted_vocal_project']['statistics']['total_ticks']
    p['shared_analysis']['sections'] = [dict(kind=kind,start_tick=a,end_tick=b)
        for kind,a,b in [('vocal',0,start*1920),('interlude',start*1920,end*1920),('vocal',end*1920,total)]]


def swept(plan):
    return [b['measure'] for b in plan['bar_assignments'] if b['pattern_id'].startswith('D_STRUM')]


class SongPlan(unittest.TestCase):
    def test_isolated_loud_guitar_bar_cannot_start_a_sweep(self):
        p = song(12)
        plan = planned(p,chords(p,[5]))
        single = next(s for s in plan['sections'] if s['measures']==[6])
        m = single['acoustic_strum']
        self.assertEqual((m['valid_bars'],m['hit_bars'],m['reason']),(1,1,'short_start'))
        self.assertFalse(m['triggered'] or single['strum_allowed'])
        self.assertEqual(swept(plan),[])

    def test_two_bar_start_requires_density_and_chord_match(self):
        for count,expected in ((2,False),(3,True)):
            p = song(6)
            notes = chords(p,[4,5],pitches=(48,52,55,58,62),offsets=FULL_TICKS[:count])
            m = planned(p,notes)['sections'][-1]['acoustic_strum']
            self.assertEqual((m['ge3_per_4beat'],m['chord_match']),(count,.60))
            self.assertEqual(m['triggered'],expected)
        p = song(6)
        m = planned(p,partial_match(p,[4,5],triads=9))['sections'][-1]['acoustic_strum']
        self.assertEqual((m['chord_match'],m['triggered']),(.58,False))

    def test_short_tail_keeps_both_sweeps_and_all_three_switches(self):
        # 四小节主歌、六小节扫弦、两小节间奏、六小节主歌、十二加一小节扫弦。
        for triads,match in ((6,.52),(8,.56)):
            p = song(31)
            interlude(p,10,12)
            notes = chords(p,[*range(4,10),*range(18,30)],offsets=FULL_TICKS)
            plan = planned(p,notes+partial_match(p,[30],triads))
            tail = plan['sections'][-1]['acoustic_strum']
            self.assertEqual((tail['chord_match'],tail['valid_bars'],tail['hit_bars']),(match,1,1))
            self.assertTrue(tail['continued'] and tail['triggered'])
            self.assertEqual(swept(plan),[*range(5,11),*range(19,32)])
            self.assertEqual(plan['main_patterns'],[ARP,FULL])
            self.assertEqual(plan['macro_switches'],3)

    def test_interlude_or_four_db_drop_stops_continuation(self):
        for gap in (False,True):
            p = song(10 if gap else 9)
            if gap:
                interlude(p,8,9)
            notes = chords(p,[*range(4,8),9 if gap else 8])
            if not gap:
                p['shared_analysis']['harmony_windows'][-1]['accompaniment_rms'] = .08*10**(-4/20)
            prev,tail = planned(p,notes)['sections'][-2:]
            self.assertTrue(prev['acoustic_strum']['triggered'])
            m = tail['acoustic_strum']
            self.assertGreater(m['lift_db'],4.5)
            self.assertFalse(m['continued'] or m['triggered'] or tail['strum_allowed'])

    def test_tail_relaxation_is_limited_to_short_windows_and_weak_drums(self):
        for length,triads,strong,expected in ((2,6,False,True),(3,6,False,False),
                                              (1,5,False,False),(1,6,True,False)):
            p = song(8+length)
            notes = chords(p,range(4,8))+partial_match(p,range(8,8+length),triads)
            if strong:
                p['shared_analysis']['harmony_windows'][-1].update(drum_ratio=.5,drum_rms=.1)
            m = planned(p,notes)['sections'][-1]['acoustic_strum']
            self.assertEqual((m['continued'],m['triggered']),(expected,expected))

    def test_drum_route_alone_does_not_open_acoustic_tail(self):
        p = song(9)
        for r in p['shared_analysis']['measure_textures']:
            r['kind'] = 'block'
        for w in p['shared_analysis']['harmony_windows'][4:8]:
            w.update(drum_rms=.1,drum_ratio=.5)
        prev,tail = planned(p,chords(p,range(4,9)))['sections'][-2:]
        self.assertTrue(prev['reference_strum'])
        self.assertFalse(prev['acoustic_strum']['triggered'])
        self.assertFalse(tail['acoustic_strum']['triggered'])

    def test_strong_drum_bar_cannot_supply_the_deciding_guitar_vote(self):
        p = song(8)
        notes = chords(p,[4,6,7])+partial_match(p,[5],triads=9)
        p['shared_analysis']['harmony_windows'][4].update(drum_rms=.1,drum_ratio=.5)
        m = planned(p,notes)['sections'][-1]['acoustic_strum']
        self.assertEqual((m['hit_bars'],m['valid_bars']),(2,4))
        self.assertFalse(m['triggered'])

    def test_tail_with_three_valid_bars_but_only_two_complete_bars(self):
        p = song(11)
        notes = chords(p,range(4,8))+partial_match(p,range(8,11))
        bars = [row for row,_,_ in _windows(p)]
        bars[-1].update(full=False,ranges=[[10*1920,10*1920+960]])
        plan = plan_song(p,bars,LIBRARY,DIGEST,packed(p,notes))
        tail = plan['sections'][-1]
        self.assertEqual((tail['full_bars'],tail['acoustic_strum']['valid_bars']),(2,3))
        self.assertTrue(tail['acoustic_strum']['continued'])

    def test_six_plus_short_break_and_quiet_verse(self):
        p = song(16)
        interlude(p,10,12)
        plan = planned(p,chords(p,range(4,10)))
        self.assertEqual(swept(plan),list(range(5,11)))
        self.assertEqual(plan['macro_switches'],2)
        self.assertEqual(plan['main_patterns'],[ARP,FOLK])
        self.assertEqual(plan['sections'][2]['reference_window'],plan['sections'][3]['reference_window'])
        self.assertEqual(plan['sections'][3]['dynamic'],plan['sections'][3]['reference_dynamic'])

    def test_jump_inside_window_and_thirteenth_tail(self):
        p = song(19)
        plan = planned(p,chords(p,range(6,19)))
        self.assertEqual(swept(plan),list(range(7,20)))
        self.assertEqual(plan['sections'][1]['measures'],[5,6])
        p = song(21)
        plan = planned(p,chords(p,range(8,21)))
        self.assertEqual(swept(plan),list(range(9,22)))
        self.assertEqual(plan['sections'][-1]['full_bars'],1)
        self.assertEqual(plan['sections'][-1]['acoustic_strum']['reason'],'lift')
        self.assertEqual(plan['recognition_config_digest'],recognition_config_digest())
        self.assertEqual(plan['policy_version'],'v2.1')
        self.assertEqual(plan['version'],2)

    def test_no_boundary_for_a_one_bar_drop_without_energy_change(self):
        p = song(8)
        events = chords(p,[4,5,7])
        p['shared_analysis']['harmony_windows'][6].update(accompaniment_rms=.08,harmonic_rms=.08)
        plan = planned(p,events)
        self.assertEqual(len(plan['sections']),2)
        self.assertEqual(swept(plan),[5,6,7,8])

    def test_original_drive_and_baseline_unchanged_by_interlude(self):
        for kind in ('block','strum'):
            p = song(18)
            interlude(p,10,12)
            shared = p['shared_analysis']
            for r in shared['measure_textures']:
                r['kind']=kind
            for w in shared['harmony_windows'][8:]:
                w.update(drum_rms=.1,drum_ratio=.5,accompaniment_rms=.1,harmonic_rms=.1)
            bars = [row for row,_,_ in _windows(p)]
            ref = deepcopy(p)
            for t in ref['shared_analysis']['measure_textures']:
                t['kind']='block'
            old = legacy.plan_song(ref,deepcopy(bars),LIBRARY,DIGEST)
            plan = plan_song(p,bars,LIBRARY,DIGEST,packed(p,[]))
            self.assertEqual(plan['baseline'],old['baseline'])
            self.assertEqual(swept(plan),swept(old))
            self.assertEqual(len(swept(plan)),8)
            for part in plan['sections']:
                orig = old['sections'][part['reference_window']-1]
                for k in ('strum_allowed','dynamic','energy','energy_score','progression'):
                    self.assertEqual(part[k],orig[k])

    def test_original_incomplete_tail_still_constrains_the_reference_plan(self):
        p = song(13)
        shared = p['shared_analysis']
        for r in shared['measure_textures']:
            r['kind'] = 'block'
        for w in shared['harmony_windows'][4:12]:
            w.update(drum_rms=.1,drum_ratio=.5,accompaniment_rms=.1,harmonic_rms=.1)
        bars = [row for row,_,_ in _windows(p)]
        bars[-1].update(full=False,ranges=[[12*1920,12*1920+960]])
        old = legacy.plan_song(p,deepcopy(bars),LIBRARY,DIGEST)
        plan = plan_song(p,bars,LIBRARY,DIGEST,packed(p,[]))
        self.assertEqual(swept(plan),swept(old))
        self.assertEqual(plan['macro_switches'],old['macro_switches'])

    def test_zero_full_bars_do_not_interrupt_or_add_switch(self):
        p = song(18)
        interlude(p,9,11)
        bars = [row for row,_,_ in _windows(p)]
        bars[8].update(full=False,ranges=[[8*1920,8*1920+360]])
        events = chords(p,[*range(4,8),*range(11,18)])
        plan = plan_song(p,bars,LIBRARY,DIGEST,packed(p,events))
        self.assertIn(9,swept(plan))
        self.assertEqual(plan['macro_switches'],1)

    def test_two_slots_keep_quiet_verse_and_limit_switches(self):
        p = song(32)
        for w in p['shared_analysis']['harmony_windows'][8:24]:
            w.update(accompaniment_rms=.04,harmonic_rms=.04)
        plan = planned(p,chords(p,range(24,32)))
        self.assertEqual(plan['main_patterns'],[ARP,FOLK])
        self.assertEqual(plan['sections'][0]['dynamic'],'p')
        self.assertTrue(any(s['energy']=='mid' for s in plan['sections']))
        p = song(72)
        plan = planned(p,chords(p,[i for i in range(72) if i//4%2]))
        self.assertLessEqual(len(plan['main_patterns']),3)
        self.assertLessEqual(plan['macro_switches'],3)
        self.assertGreater(plan['strum_bar_count'],0)

    def test_too_short_to_switch_and_not_enough_energy(self):
        p = song(10)
        self.assertEqual(planned(p,chords(p,[8,9]))['strum_bar_count'],0)
        p = song()
        events = chords(p,range(4,8))
        for w in p['shared_analysis']['harmony_windows'][4:]:
            w['accompaniment_rms']=.03
        self.assertEqual(planned(p,events)['sections'][-1]['acoustic_strum']['reason'],'low_lift')

    def test_match_actual_actions_and_deterministic_ties(self):
        for key in (SYNC,FULL,FOLK,ROCK):
            p = song()
            for bar in p['harmony_v2']['measures'][4:7]:
                e, = bar['events']
                bar['events']=[dict(e,end_at=960),dict(e,at=960,chord_id='second')]
            events = []
            for row,segments,_ in list(_windows(p))[4:]:
                pat = LIBRARY[key]
                origin = row['start_tick']
                actions,_ = realize_bar(dict(row,local_grip_fallback=False,dynamic='mf'),segments,pat)
                played = [a['start_tick'] for a in actions if a['kind']=='strum']
                self.assertEqual(played,list(sweep_attacks(row,pat)))
                if len(segments)==2:
                    self.assertIn(origin+960,played)
                events += chords(p,[row['measure']-1],offsets=[t-origin for t in played])
            plan = planned(deepcopy(p),events)
            self.assertEqual(plan['rhythm_scores'][key],1.)
            self.assertEqual(plan['main_patterns'][-1],key)
            self.assertEqual(planned(p,events[::-1]),plan)
        p = song()
        for bar in p['harmony_v2']['measures']:
            e, = bar['events']
            bar['events']=[dict(e,end_at=960),dict(e,at=960,chord_id='second')]
        full = [t for t,k,_ in LIBRARY[FULL].slots(1920) if k!='air']
        plan = planned(p,chords(p,range(8),offsets=full))
        self.assertEqual(plan['rhythm_scores'][SYNC],plan['rhythm_scores'][FULL])
        self.assertEqual(plan['main_patterns'],[FULL])

    def test_tempo_and_temporary_meters(self):
        for bpm in (67,109):
            p = song(bpm=bpm)
            plan = planned(p,chords(p,range(8)))
            self.assertEqual(set(plan['rhythm_scores']),{ROCK,FOLK})
        for meter in ((2,4),(3,4),(4,8),(6,8),(4,4)):
            p = song(meter=meter)
            plan = planned(p,chords(p,range(8),offsets=range(0,1920,240)))
            self.assertEqual(len(swept(plan)),8)
            self.assertTrue(all(LIBRARY[b['pattern_id']].meter==b['meter'] for b in plan['bar_assignments']))
        p = song()
        bars = [row for row,_,_ in _windows(p)]
        bars[3].update(meter='2/4',end_tick=6720,ranges=[[5760,6720]])
        plan = plan_song(p,bars,LIBRARY,DIGEST,packed(p,chords(p,range(8))))
        self.assertEqual(bars[3]['pattern_id'],'D_STRUM_2_4_8')
        self.assertEqual(plan['macro_switches'],0)
