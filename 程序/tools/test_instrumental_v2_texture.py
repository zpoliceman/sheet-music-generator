"""Fingerstyle regression on real bar-relative slots, using deterministic source evidence."""
import unittest

from accompaniment_analysis import SongClock
from instrumental_fingerstyle_v2 import add_texture
from test_instrumental_rhythm_v2 import score


def interval(a,z):
    return dict(start_tick=a,end_tick=z,section='intro',section_id='i')


def chord(a,z,frets=None,bass=0,grip='C'):
    return dict(start_tick=a,end_tick=z,frets=frets or {'5':3,'4':2,'3':0,'2':1,'1':0},
                chord_id=f'{grip}_{a}',grip_id=grip,capo=0,bass_pc=bass,root_pc=0,quality='')


def lead(t,z,p,s,f):
    return dict(id=f'lead_{t}',start_tick=t,end_tick=z,pitch_midi=p,string=s,fret=f,
                source_request_pitch_midi=p,role='instrumental_melody',melody_accent=True)


def arrange(leads=(), *, allowed=None, activity=None, ringout=(), rests=(), chords=None, meter=(4,4),
            pickup=None, source=(), fixed=()):
    document=score([],meter=meter,count=2,pickup_ticks=pickup)
    vocal=document['accepted_vocal_project']
    clock=SongClock(vocal)
    bars=vocal['timing']['measure_timeline']
    total=bars[-1]['end_tick']
    if allowed is None:
        allowed=[interval(0,total)]
    if chords is None:
        chords=[chord(0,total)]
    result=add_texture(document['arrangements']['guitar'],bars,list(leads),list(fixed),allowed,chords,
                       [{'tick':0,'position':1}],clock,{},activity=activity,source_attacks=source,
                       ringout=ringout,rests=rests)
    return [n for n in result if n.get('instrumental_arrangement_v2')]


class SourceTextureTests(unittest.TestCase):
    def test_change_of_bass_at_downbeat_and_split_chord_without_melody(self):
        # A 360-tick pickup shifts the downbeat and the second chord half a measure later.
        chords=[chord(0,360),chord(360,1320),chord(1320,2280,{'6':3,'4':0,'3':0,'2':0},7,'G')]
        beds=arrange(pickup=360,allowed=[interval(360,2280)],activity=[interval(360,2280)],chords=chords)
        roots=[(n['start_tick'],n['pitch_midi']) for n in beds if n['role']=='bass']
        self.assertIn((360,48),roots)
        self.assertIn((1320,43),roots)
        self.assertGreater(len({n['string'] for n in beds if n['role']=='harmony'}),1)
        self.assertTrue(all(54<=n['velocity']<=62 for n in beds if n['role']=='harmony'))

    def test_one_free_inner_string_is_silent_on_third_uninterrupted_tap(self):
        chords=[chord(0,3840,{'5':3,'3':0})]
        kw=dict(allowed=[interval(0,960)],activity=[interval(0,960)],chords=chords,
                source=[t/960 for t in (0,240,480,720)])
        beds=arrange(**kw)
        self.assertEqual([n['start_tick'] for n in beds if n['role']=='harmony'],[240,480])
        # The main voice between the second and third taps breaks the physical repetition.
        beds=arrange([lead(600,720,64,1,0)],**kw)
        self.assertIn(720,[n['start_tick'] for n in beds if n['role']=='harmony'])

    def test_bass_can_ring_across_bar_and_stop_on_capo_compatible_chord_boundary(self):
        allowed=[interval(0,480)]
        chords=[chord(0,1920),chord(1920,3840)]
        beds=arrange(allowed=allowed,activity=allowed,ringout=[interval(480,2467)],
                     rests=[interval(2467,3840)],chords=chords)
        bass=next(n for n in beds if n['role']=='bass')
        self.assertEqual(bass['end_tick'],2400)
        self.assertTrue(all(n['start_tick']<480 for n in beds))
        chords[1]=chord(1920,3840,{'6':3,'4':0},7,'G')
        bass=next(n for n in arrange(allowed=allowed,activity=allowed,ringout=[interval(480,2467)],
                                     chords=chords) if n['role']=='bass')
        self.assertEqual(bass['end_tick'],1920)

    def test_real_breath_and_clipped_interval_never_make_fractional_fills(self):
        allowed=[interval(0,3840)]
        evidence=[interval(0,355),interval(720,775),interval(1100,1709)]
        beds=arrange([lead(0,1440,64,1,0)],allowed=allowed,activity=evidence)
        self.assertTrue(beds)
        for n in beds:
            self.assertEqual(n['start_tick']%120,0)
            self.assertEqual((n['end_tick']-n['start_tick'])%120,0)
            self.assertGreaterEqual(n['end_tick']-n['start_tick'],120)
            self.assertTrue(any(r['start_tick']<=n['start_tick']<n['end_tick']<=r['end_tick'] for r in evidence))
        self.assertFalse(any(355<=n['start_tick']<1100 for n in beds))

    def test_source_supported_compound_eighths_and_absent_evidence_fallback(self):
        self.assertEqual(arrange(),[])
        self.assertEqual(arrange([lead(0,1440,67,1,3)],activity=[]),[])
        beds=arrange(meter=(6,8),activity=[interval(0,1440)],source=[i/4 for i in range(6)])
        self.assertEqual([n['start_tick'] for n in beds],[0,240,480,720,960,1200])
        self.assertEqual([n['start_tick'] for n in beds if n['role']=='bass'],[0,720])

    def test_reserved_bass_string_is_released_on_a_sixteenth_before_future_melody(self):
        fixed=[lead(367,650,50,5,5)]
        beds=arrange(allowed=[interval(0,960)],activity=[interval(0,960)],fixed=fixed)
        bass=next(n for n in beds if n['role']=='bass')
        self.assertEqual(bass['end_tick'],360)

    def test_decay_from_preceding_beat_does_not_create_downbeat_bass(self):
        # A preceding source pickup still colours the energy envelope at the bar line.
        allowed=[interval(1440,2130)]
        tail=[interval(2130,3600)]
        evidence=[interval(1440,2040)]
        played=arrange(allowed=allowed,activity=evidence,ringout=tail,
                       source=[1660/960],chords=[chord(0,1920),chord(1920,3840)])
        self.assertFalse(any(n['start_tick']==1920 for n in played))
        played=arrange(allowed=allowed,activity=evidence,ringout=tail,
                       source=[1660/960,1940/960],chords=[chord(0,1920),chord(1920,3840)])
        self.assertEqual(next(n['end_tick'] for n in played if n['start_tick']==1920),3600)

    def test_same_energy_distinguishes_isolated_quarter_and_eighth_attacks(self):
        area=[interval(0,1920)]
        def slots(ticks):
            # Four adjacent tracks can all observe the very same attack.
            detected=[(t+d)/960 for t in ticks for d in (0,8,17,29)]
            return [(n['start_tick'],n['texture_subdivision'])
                    for n in arrange(allowed=area,activity=area,source=detected)]
        self.assertEqual(slots([0]),[(0,'isolated')])
        self.assertEqual(slots(range(0,1920,480)),[(t,'pulse') for t in range(0,1920,480)])
        self.assertEqual(slots(range(0,1920,240)),[(t,'eighth') for t in range(0,1920,240)])
