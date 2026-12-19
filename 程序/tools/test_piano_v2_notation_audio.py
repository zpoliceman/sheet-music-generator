"""Stage 3 score and playback regressions. Set PIANO_STAGE3_RUN for real exports."""
from __future__ import annotations

from copy import deepcopy
import subprocess
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace as NS
import unittest
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import mido
import numpy as np

from accompaniment_analysis import SongClock

HTML = str(Path(__file__).resolve().parents[1] / 'HTML')
if HTML not in sys.path:
    sys.path.insert(0, HTML)

from piano_printing.engrave import display_chord, harmony_tick, mei_check, paginate, turn_cost, turn_window
from piano_v2_audio import (audit_attacks, audit_midi, decode, frame, inspect_quiet, limit, measure,
                            performance, rest_frames, silence, write_midi)
from piano_v2_musicxml import export, readback, score
from piano_v2_notation import accidentals, beams, plan, spelling
from piano_v2_source import PianoClock
from piano_v2_stage import unpack
from score_audio_delivery import audio_frames


def example():
    key = dict(tonic='Db', mode='major', fifths=-5)
    after = dict(tonic='D', mode='major', fifths=2)
    bars = [dict(number=i, start_tick=a, end_tick=z, meter=m, pickup=i==1)
            for i,(a,z,m) in enumerate(((0,240,[4,4]), (240,1680,[6,8]),
                                        (1680,2640,[4,8]), (2640,3600,[2,4]),
                                        (3600,5880,[4,4])), 1)]
    def vocal(t, pitch, duration, **kw):
        return dict(start_tick=t, duration_ticks=duration, pitch_midi=pitch, dots=0,
                    type='eighth', id=f'vocal_{t}_{pitch}', **dict(dict(grace=False,ties=[]),**kw))
    project = dict(timing=dict(score_start_quarter=0, knots=[dict(quarter=q,seconds=t)
                       for q,t in [(0,.24),(2,1.24),(12.25,7.39)]]),
                   first_source_meter_correction=True,
                   statistics=dict(bar_ticks=1920,total_ticks=5880),
                   notation=dict(key=key,key_segments=[dict(start_tick=1680,key=after)]),
                   events=[vocal(0,64,0,grace=True,anchor_id='a',grace_steal_percent=20),
                           vocal(0,65,240,piece_id='a',slurs=[dict(type='stop',number=1)],
                                 lyric=dict(character_index=0,text='唱',extend=None)),
                           vocal(240,67,240,lyric=dict(character_index=1,text='inside',extend='start')),
                           vocal(480,68,240,lyric=dict(character_index=1,text=None,extend='stop')),
                           vocal(1440,61,240,ties=['start']),
                           vocal(1680,61,240,ties=['stop'],lyric=dict(text='字',extend=None,character_index=2))],
                   lyrics=dict(characters=[dict(index=1,text='inside',english_syllables=[
                       dict(nucleus_start_seconds=.50), dict(nucleus_start_seconds=.74)])]),
                   unpitched_lyric_cues=[dict(start_tick=1027,text='啊')])
    src=NS(song='Test',binding={},accepted_vocal_project=project,actual_measure_timeline=bars,
           clock=PianoClock(project),gate=dict(rest_intervals=[],ringout_intervals=[]),
           chords=[dict(chord_id='h1',at=720,start_tick=960,quality='',sounding_name='Db/F')])
    notes=[]
    def put(t, z, pitch, hand, role):
        notes.append(dict(id='pn_'+str(len(notes)), pitch_midi=pitch,on_tick=t,written_end_tick=z,
                          key_up_tick=z-20, hand=hand, finger=2, velocity=66, voice_role=role,
                          measure=next(b['number'] for b in bars if b['start_tick']<=t<b['end_tick']),
                          section_id='test'))
    for i in range(6):
        put(240+i*240,480+i*240,64+i,'right','melody')
    put(240,480,70,'right','accompaniment')
    put(360,840,60,'right','inner')
    put(240,1920,37,'left','bass')
    put(480,720,49,'left','bass_motion')
    put(3600,5880,65,'right','melody')
    arr=NS(binding={},notes=notes,score_end_tick=5880,
           pedal=[dict(tick=t,control=64,value=v) for t,v in [(270,127),(1440,0),(3600,127)]],
           form_plan=dict(bar_assignments=[dict(measure=b['number'],start_tick=b['start_tick'],energy=.5,
                           section='vocal',form='verse' if b['number']<3 else 'chorus') for b in bars]))
    return src,arr


class ScoreTests(unittest.TestCase):
    def setUp(self):
        self.s,self.a=example()
        self.b=plan(self.s,self.a)
        self.data=score(self.s,self.b)
        self.root=ET.fromstring(self.data)

    def test_chord_degrees_slash_bass_and_tie(self):
        for name, note, token in [('B♭maj7',58,('B',-1)),('Gb',70,('B',-1)),('C/Eb',63,('E',-1)),
               ('Fm',68,('A',-1)),('Cm',63,('E',-1)),('Gm',70,('B',-1)),('Dm7b5',68,('A',-1)),
               ('C7',58,('B',-1)),('A',61,('C',1)),('B',63,('D',1)),('F♯',70,('A',1)),
               ('C#',65,('E',1)),('E/G#',68,('G',1)),('G#',68,('G',1))]:
            with self.subTest(name=name):
                self.assertEqual(spelling(note,0,dict(sounding_name=name))[:2],token)
        self.s.chords = [dict(start_tick=240,end_tick=1680,sounding_name='Db'),
                         dict(start_tick=1680,end_tick=2640,sounding_name='C#')]
        bars=plan(self.s,self.a)
        self.assertEqual([n['spell'] for b in bars for n in b['lanes'][2,3]
                          if n.get('pitch_midi')==37], [('D',-1,2)]*2)

    def test_walden_and_rain(self):
        directory=os.getenv('PIANO_TEST_INPUTS') or os.getenv('PIANO_STAGE3_RUN')
        if directory:
            s,a=unpack(Path(directory)/'20.json.gz')
            self.assertIn('瓦尔登湖',s.song)
            bars=plan(s,a)
            self.assertEqual(bars[11]['harmonies'][0]['sounding_name'],'C')
            # 第 12 个数组下标是印刷第 13 小节。两个位置都核对左右手。
            for index in (5,12):
                b=bars[index]
                self.assertEqual(b['harmonies'][0]['sounding_name'],'Bbmaj7')
                self.assertEqual([n['spell'] for (p,v),lane in b['lanes'].items() if p==2
                                  for n in lane if (n['pitch_midi'] or 0)%12==10],
                                 [('B',-1,3),('B',-1,3),('B',-1,2)])
            s,a=unpack(Path(directory)/'14.json.gz')
            self.assertIn('雨天',s.song)
            bars=plan(s,a)
            self.assertEqual([b['key']['fifths'] for b in bars[41:43]],[-5,2])
            last,first=bars[41]['lanes'][1,1][-1],bars[42]['lanes'][1,1][0]
            self.assertIn('start',last['ties'])
            self.assertIn('stop',first['ties'])
            self.assertEqual(last['spell'],first['spell'])
            self.assertEqual(first['spell'],('A',0,4))
        else:
            # Keep a small portable regression after the private snapshots are removed.
            for midi in (46,58,58):
                self.assertEqual(spelling(midi,0,dict(sounding_name='Bbmaj7'))[:2],('B',-1))
            self.test_signature_change_carries_spelling_and_written_release()

    def test_roundtrip_two_parts_actual_lengths(self):
        with TemporaryDirectory() as d:
            stats=export(d,self.s,self.a)
            self.assertEqual(stats['differences'],0)
            self.assertEqual(stats['cues'],1)
            with ZipFile(Path(d)/'钢琴弹唱谱.mxl') as f:
                self.assertEqual(f.read('score.musicxml'),self.data)
        self.assertEqual(self.root.findtext("./part[@id='P2']/measure/attributes/staves"),'2')
        self.assertEqual([int(n.text) for n in self.root.findall('.//backup/duration')],
                         [240,1440,1440,1440,960,960,2280])
        self.assertTrue(self.root.findall('.//forward'))
        self.assertTrue(self.root.findall('.//chord'))
        for b in self.b:
            if b['number']!=2:
                self.assertTrue({(2,2),(2,4)}.isdisjoint(b['lanes']))
        self.assertEqual(set(self.b[1]['lanes']),{(1,1),(2,1),(2,2),(2,3),(2,4)})

    def test_signature_change_carries_spelling_and_written_release(self):
        self.assertNotEqual(spelling(61,-5),spelling(61,2))
        for key in ((1,1),(2,3)):
            first=next(n for n in self.b[1]['lanes'][key] if 'start' in n['ties'])
            last=next(n for n in self.b[2]['lanes'][key] if 'stop' in n['ties'])
            self.assertEqual(first['spell'],last['spell'])
        self.assertEqual(self.root.findtext(".//note[@id='pn_0']/duration"),'240')
        self.assertEqual(self.a.notes[0]['key_up_tick'],460)

    def test_grace_slur_tied_lyrics_english(self):
        self.assertEqual(len(self.root.findall('.//grace')),1)
        self.assertEqual([e.get('type') for e in self.root.findall('.//slur')],['start','stop'])
        self.assertEqual([e.text for e in self.root.findall('.//lyric/text')],['唱','in','side','字'])
        self.assertEqual(self.root.findtext(".//note[@id='v6']/lyric/text"),'字')

    def test_main_beats_and_compound_beams(self):
        for meter, groups in [([6,8],[3,3]),([4,8],[2,2]),([4,4],[2]*4),([3,4],[2]*3),([2,4],[2]*2)]:
            seq=[dict(start_tick=i*240,duration_ticks=240,type='eighth',pitch_midi=64)
                 for i in range(sum(groups))]
            beams(seq,dict(meter=meter,start_tick=0))
            self.assertEqual([n['beams'][0][1] for n in seq],
                             sum((['begin']+['continue']*(k-2)+['end'] for k in groups),[]))

    def test_same_staff_two_voices_chronological_accidentals(self):
        def n(staff,voice,t,alt):
            return dict(start_tick=t,voice=voice,staff=staff,spell=('C',alt,4),pitch_midi=60+alt,ties=[])
        rows=[n(1,1,240,1),n(1,2,0,1),n(1,2,360,0),n(2,3,120,1)]
        accidentals(rows,0)
        self.assertEqual([r.get('accidental') for r in rows],[None,'sharp','natural','sharp'])

    def test_corrupt_score_rejected(self):
        for selector,field,value in [('.//pitch/step',None,'A'),('.//pitch/octave',None,'1'),
                   ('.//note/duration',None,'234'),('.//voice',None,'4'),('.//lyric/text',None,'错'),
                   ('.//tied','type','stop'),('.//tie','type','stop'),('.//harmony/offset',None,'719'),
                   ('.//backup/duration',None,'1'),('.//beam',None,'continue')]:
            root=deepcopy(self.root)
            node=root.find(selector)
            if field:
                node.set(field,value)
            else:
                node.text=value
            with self.subTest(selector=selector),self.assertRaises(ValueError):
                readback(ET.tostring(root),self.s,self.a,self.b)
        for extra in (True,False):
            root=deepcopy(self.root)
            m=root.find('part/measure')
            if extra:
                m.append(deepcopy(m.find('note')))
            else:
                m.remove(m.find('note'))
            with self.assertRaises(ValueError):
                readback(ET.tostring(root),self.s,self.a,self.b)

    def test_harmony_id_location_and_glyphs(self):
        self.assertEqual(harmony_tick('4',8),720)
        self.assertEqual(harmony_tick('4',4),1440)
        self.assertEqual(harmony_tick('1.6188',4),297)
        self.assertEqual(display_chord('Db/F# Bm7b5 ♮'),'D♭/F♯ Bm7♭5 ♮')
        bar=dict(number=1,lanes={},meter=[6,8],harmonies=[dict(chord_id='h',sounding_name='Db/F',at=720)])
        sample='<mei><measure n="1"><harm xml:id="new" tstamp="4" staff="2">D♭/F</harm></measure></mei>'
        self.assertEqual(mei_check(sample,[bar])[1],{'new':'h'})
        with self.assertRaises(ValueError):
            mei_check(sample.replace('staff="2"','staff="1"'),[bar])

    def test_no_single_measure_or_single_system_tail(self):
        rows,breaks=paginate(self.b*8,self.a,self.s.clock)
        self.assertTrue(all(3<=j-i<=5 for i,j in rows))
        self.assertEqual(len(rows)%3,0)
        self.assertEqual(sum(x=='new-page' for x in breaks.values()),len(rows)//3-1)

    def test_turn_uses_key_up_before_downbeat(self):
        self.assertLess(turn_cost(turn_window(self.a, 3600, self.s.clock)),
                        turn_cost(turn_window(self.a, 480, self.s.clock)))
        self.assertLess(turn_cost([dict(free=.5,interval=.7)]),
                        turn_cost([dict(free=.01,interval=.7)]))


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.s,self.a=example()

    def test_trailing_silent_pickup_does_not_restart_intro(self):
        from piano_v2_audio import sections
        rows=self.a.form_plan['bar_assignments']
        rows[-2].update(section='outro')
        rows[-1].update(section='intro',texture='silence')
        self.assertEqual(list(sections(self.a))[-1],(2640,'outro'))

    def test_midi_clock_cc_and_release(self):
        with TemporaryDirectory() as d:
            path=Path(d)/'p.mid'
            result=write_midi(path,self.s,self.a)
            self.assertLessEqual(result['max_error_ms'],1.)
            self.assertEqual(result['cc_per_channel'],4)
            self.assertEqual(result['meters'],[(0,4,4),(240,6,8),(1680,4,8),(2640,2,4),(3600,4,4)])
            self.assertGreater(result['max_delay_ms'],0)
            self.assertLessEqual(result['max_delay_ms'],12)
            self.assertEqual(len(mido.MidiFile(path).tracks),3)
            self.assertIn((240,460,64,0,66,240),list(performance(self.s,self.a)))

    def test_detect_midi_damage(self):
        with TemporaryDirectory() as d:
            path=Path(d)/'p.mid'
            write_midi(path,self.s,self.a)
            for kind,field,value in [('note_on','note',65),('note_on','velocity',39),
                                     ('note_off','time',0),('control_change','value',3),
                                     ('time_signature','numerator',5),('set_tempo','tempo',600001)]:
                m=mido.MidiFile(path)
                target=next(x for t in m.tracks for x in t if x.type==kind)
                setattr(target,field,value)
                bad=Path(d)/'bad.mid'
                m.save(bad)
                with self.subTest(kind=kind),self.assertRaises(ValueError):
                    audit_midi(bad,self.s,self.a)

    def test_positive_preroll_negative_origin(self):
        v=self.s.accepted_vocal_project
        c=SongClock(v)
        self.assertEqual(frame(c,0),10584)
        self.assertEqual(audio_frames(c),int(7.89*44100))
        v['timing']['knots'][0]['seconds']=-3.451252570820511
        c=SongClock(v)
        self.assertEqual(frame(c,0),0)
        self.assertEqual(audio_frames(c),int(np.ceil((7.89+3.451252570820511)*44100)))

    def test_stereo_rest_and_vocal_peak(self):
        x=np.full((5000,2),.8,'f')
        x[:,1]*=-.5
        vox=np.full_like(x,.54)
        y=limit(x,2,vox)
        silence(y,[(1500,3000)])
        self.assertEqual(np.max(np.abs(y[1500:3000])),0)
        self.assertLessEqual(np.max(np.abs(y)),.92)
        self.assertLess(np.max(np.abs(y+vox)),1.)
        self.assertFalse(np.array_equal(y[:,0],y[:,1]))

    def test_pcm_and_codec_windows(self):
        x=np.ones((5200,2),'f')
        windows=[(0,2000),(2300,4000)]
        silence(x,windows)
        self.assertTrue(np.all(x[4000:]==1))
        self.assertTrue(np.all(x[:2000]==0))
        dec=x.copy()
        dec[575]=dec[848]=.001
        self.assertEqual(inspect_quiet(dec,windows,x)[0]['interior_peak'],0)
        for i in (576,847):
            bad=dec.copy()
            bad[i]=.00011
            with self.assertRaises(ValueError):
                inspect_quiet(bad,windows,x)
        x[1999]=1e-10
        with self.assertRaises(ValueError):
            inspect_quiet(dec,windows,x)

    def test_detect_delayed_or_removed_transient(self):
        x=np.zeros((5000,2),'f')
        x[2000:]=np.random.default_rng(42).normal(size=(3000,2))
        self.assertEqual(audit_attacks(x,x,[(0,2000)],[2000])[0]['lag'],0)
        for shift in (1,32,576):
            with self.assertRaises(ValueError):
                audit_attacks(x,np.roll(x,shift,axis=0),[(0,2000)],[2000])


if os.environ.get('PIANO_STAGE3_RUN'):
    class ReleaseChecks(unittest.TestCase):
        def test_cpt_fonts(self):
            from piano_printing.proof import check_fonts, characters
            text='D♭/F♯ ♮ 降还原'
            check_fonts(text)
            with TemporaryDirectory() as tmp:
                pdf=Path(tmp)/'check.pdf'
                subprocess.run([os.environ['CHROME'],'-c',"""
import sys
from playwright.sync_api import sync_playwright
with sync_playwright() as pw:
    browser=pw.chromium.launch()
    page=browser.new_page()
    page.set_content('<meta charset="utf-8"><b style="font: bold 18pt DejaVu Sans, Noto Sans CJK SC">'+sys.argv[1]+'</b>')
    page.evaluate('document.fonts.ready')
    page.pdf(path=sys.argv[2])
    browser.close()
""",text,str(pdf)],check=True)
                output=subprocess.check_output(['pdftotext','-raw',str(pdf),'-']).decode()
                self.assertEqual(characters(output),characters(text))

        def test_real_clocks_pcm_and_midi(self):
            base=Path(os.environ['PIANO_STAGE3_RUN'])
            release=Path(os.environ['ROOT'])/'主机回传/乐谱'
            origins=set()
            for file in sorted(base.glob('*.json.gz')):
                s,a=unpack(file)
                folder=base/'out'/file.name.split('.')[0]
                clock=SongClock(s.accepted_vocal_project)
                with self.subTest(song=s.song):
                    origins.add(round(clock.seconds(0),6))
                    self.assertEqual(audit_midi(folder/'钢琴弹唱谱.mid',s,a)['differences'],0)
                    x=decode(folder/'钢琴弹唱谱.mp3')
                    self.assertEqual(len(x),audio_frames(clock))
                    self.assertEqual(len(s.tracks),4)
                    for role,track in s.tracks.items():
                        other=decode(release/s.song/track['name'])
                        self.assertEqual(len(x),len(other))
                        if role=='vocals_audio':
                            self.assertLess(np.max(np.abs(x+other)),1.)
                    events=[frame(clock,n[0]) for n in performance(s,a)]
                    rests=rest_frames(s,clock,len(x),events)
                    report=measure(x,rests)
                    self.assertLessEqual(report['peak'],.92)
                    self.assertLessEqual(report['dBTP'],-1.5)
                    self.assertTrue(-20<=report['LUFS']<=-18)
                    self.assertGreater(report['side_rms'],0)
                    if clock.seconds(0)>0:
                        rests.append((0,frame(clock,0)))
                    import json
                    data=json.loads((folder/'audio.json').read_bytes())['audio']
                    self.assertEqual(inspect_quiet(x,sorted(rests)),
                        [{k:v for k,v in r.items() if k!='pcm_peak'} for r in data['windows']])
                    self.assertTrue(all(r['pcm_peak']==r['guard_right']==0 for r in data['windows']))
                    self.assertTrue(data['attacks'])
                    self.assertTrue(all(r['lag']==0 and r['first_sample']>0 for r in data['attacks']))
            self.assertTrue({.24,-3.451253}.issubset(origins))


if __name__=='__main__':
    unittest.main()
