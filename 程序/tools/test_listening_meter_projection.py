"""Regression examples independent of song titles; run with the project's model Python."""
import unittest
from types import SimpleNamespace
import numpy as np
from listening_meter_projection import boundaries, mark_clock_evidence, observed_end, phrase_transfers
from listening_clock_queue import subtract, union
from source_accompaniment_quality import independent_attack, release_window


class ListeningMeterTests(unittest.TestCase):
    def setUp(self):
        self.bars=[dict(number=i+1,start_tick=i*1920,end_tick=(i+1)*1920,start_seconds=i*2.,
                        end_seconds=(i+1)*2.,pickup=False,meter=[4,4]) for i in range(8)]
        self.clock=[dict(quarter=i,seconds=i*.5) for i in range(33)]

    def test_only_unobserved_empty_tail_is_trimmed(self):
        mark_clock_evidence(self.bars,[dict(seconds=14.,purpose='held_note_measure_closure_only')])
        self.assertEqual(observed_end(self.bars,13440),7)
        self.assertEqual(observed_end(self.bars,13441),8)
        self.assertEqual(observed_end(self.bars[:-1],20),7)

    def test_phase_ends_at_reviewed_boundary(self):
        op=dict(kind='phase',printed_bar=3,old_time=4.,downbeat=4.5,through=6.5)
        bars=boundaries(self.bars,self.clock,0,[op],14000)
        self.assertEqual([x['start_seconds'] for x in bars],[0.,2.,4.5,6.5,8.,10.,12.,14.])

    def test_release_retains_last_sounding_note(self):
        op=dict(kind='terminal',printed_bar=6,old_time=10.,text='自由收尾')
        out=boundaries(self.bars,self.clock,0,[op],15000)
        self.assertEqual(len(out),6)
        self.assertEqual(out[-1]['end_tick'],15000)

    def test_ritardando_preserves_fractional_final_boundary(self):
        ops=[dict(kind='anchor',printed_bar=6,old_time=10.,downbeat=10.25,grid_ticks=120)]
        self.assertEqual(boundaries(self.bars,self.clock,0,ops,14000)[5]['start_tick'],9840)

    def test_same_words_different_local_phase(self):
        chars=[];notes=[]
        for j,base in enumerate([0,8,16]):
            # Each occurrence spans two measures. The second starts one beat later.
            for index in range(8):
                tick=(base+index+(j==1))*480
                chars.append(dict(index=len(chars),line_index=j,text=str(index),start_seconds=tick/960.,end_seconds=tick/960.+.1))
                notes.append(dict(anchor=True,lyric_index=len(chars)-1,pitch_midi=60+index,start_tick=tick))
        vocal=dict(timing=dict(measure_timeline=self.bars,knots=self.clock),lyrics=dict(characters=chars),quantized_notes=notes)
        op=dict(line=0,accents=[[0,0],[0,4]],through=3.5)
        self.assertEqual([o['printed_bar'] for o in phrase_transfers(vocal,op)],[3])
        for n in notes[8:16]:
            n['pitch_midi']+=n['lyric_index']
        self.assertEqual(list(phrase_transfers(vocal,op)),[])

    def test_decay_preserves_new_pitch_and_genuine_reattack(self):
        t=np.arange(400)*.02
        rms=np.exp(-t*.65);held=np.vstack([rms,np.zeros_like(t)])
        self.assertIsNotNone(release_window(rms,.02))
        f=SimpleNamespace(rms=rms.copy(),activations=held.copy())
        self.assertFalse(independent_attack(f,80,7))
        f.activations[1,80:84]=.6
        self.assertTrue(independent_attack(f,80,7))
        f.activations=held.copy();f.rms[80:83]*=1.8
        self.assertTrue(independent_attack(f,80,7))
        self.assertIsNone(release_window(np.ones_like(t),.02))

    def test_partial_answers_and_overlapping_flags(self):
        self.assertEqual(subtract([[0,20],[10,30]],[[5,10],[10,15],[25,30]]),[[0,5],[15,25]])


if __name__=='__main__':
    unittest.main()
