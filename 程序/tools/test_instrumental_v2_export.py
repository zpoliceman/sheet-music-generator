"""Check exact acoustic releases and the stored conductor timeline independently."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
import xml.etree.ElementTree as ET

from accompaniment_export import _exact_slices, _xml_ratio, validate_midi, write_midi
from guitar_readability_acceptance import _xml_notes


class InstrumentalExportTests(unittest.TestCase):
    def test_fractional_release_and_following_rest_close_the_measure(self):
        with TemporaryDirectory() as tmp:
            output=Path(tmp)/'score.musicxml'
            root=ET.fromstring('<score-partwise><part><measure number="1"/></part></score-partwise>')
            bar=root.find('part/measure')
            for a,b in ((0,249),(249,480)):
                row,=_exact_slices(a,b,480)
                node=ET.SubElement(bar,'note')
                if a==0:
                    pitch=ET.SubElement(node,'pitch')
                    ET.SubElement(pitch,'step').text='C'
                    ET.SubElement(pitch,'octave').text='4'
                    technical=ET.SubElement(ET.SubElement(node,'notations'),'technical')
                    ET.SubElement(technical,'string').text='2'
                    ET.SubElement(technical,'fret').text='1'
                else:
                    ET.SubElement(node,'rest')
                ET.SubElement(node,'type').text=row['type']
                ET.SubElement(node,'duration').text=str(b-a)
                _xml_ratio(node,row)
            timeline=[dict(start_tick=0,end_tick=480,number=1)]
            ET.ElementTree(root).write(output)
            intervals,report=_xml_notes(output,timeline,True)
            self.assertTrue(report['valid'],report)
            self.assertEqual(intervals,[(60,0,249,2,1)])
            bar.find('note/time-modification/normal-notes').text='3'
            ET.ElementTree(root).write(output)
            self.assertFalse(_xml_notes(output,timeline,True)[1]['valid'])

    def test_projected_score_closes_midi_on_real_end(self):
        with TemporaryDirectory() as tmp:
            path=Path(tmp)/'score.mid'
            guitar=dict(instrument='guitar',notes=[dict(id='a',string=2,pitch_midi=60,
                    start_tick=0,end_tick=249,velocity=89)],instrumental_arrangement_v2={'version':1})
            vocal=dict(timing={'meter':[4,4]},statistics={'total_ticks':480},
                       notation={'key':{'tonic':'C','mode':'major'}},
                       tempo_events=[{'tick':0,'bpm':90},{'tick':960,'bpm':110}])
            write_midi(path,guitar,vocal)
            self.assertTrue(validate_midi(path,guitar,vocal)['valid'])
            import mido
            data=mido.MidiFile(path)
            self.assertEqual({sum(m.time for m in track) for track in data.tracks},{480})
            data.tracks[1][-1].time+=1
            data.save(path)
            self.assertFalse(validate_midi(path,guitar,vocal)['valid'])
