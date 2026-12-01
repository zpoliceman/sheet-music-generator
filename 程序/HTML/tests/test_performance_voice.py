import unittest
from xml.etree import ElementTree as ET

from HTML.printing.notation import NS
from HTML.printing.performance import four_bar_rows, place_subdivisions
from HTML.printing.performance_voice import VocalMeasure


def rendered_rows(*args):
    return [row for row, voices in four_bar_rows(*args)]


def vocal_measure():
    layer = ET.Element(NS+'svg', x='15', viewBox='39 0 370 190')
    for event, tick, x, pitch, grace in [('g', 0, 70, '4', True), ('n', 0, 96, '5', False),
                                         ('s', 60, 130, '3', False)]:
        group = ET.SubElement(layer, NS+'g', {'class': 'vocal-time-glyph', 'data-event-id': event,
                              'data-part': '0', 'data-start-tick': str(tick), 'data-grace': str(grace).lower()})
        ET.SubElement(group, NS+'text', x=str(x), y='123', attrib={'font-size': '19' if grace else '28'}).text = pitch
    ET.SubElement(layer, NS+'circle', cx='70', cy='98', r='2')
    ET.SubElement(layer, NS+'line', x1='64', x2='76', y1='131', y2='131')
    ET.SubElement(layer, NS+'path', d='M 96 95 Q 113 82 130 95')
    ET.SubElement(layer, NS+'text', x='96', y='171', attrib={'font-size': '24', 'data-lyric':'1'}).text = '得'
    return VocalMeasure(dict(svg=ET.tostring(layer, encoding='unicode'), sung=True, cues=[]))


class PerformingVoiceTests(unittest.TestCase):
    def test_lower_octave_dot_stays_above_the_compacted_duration_strokes(self):
        voice=vocal_measure()
        for y in (145,150,155,177):
            ET.SubElement(voice.layer,NS+'line',x1='90',x2='102',y1=str(y),y2=str(y),
                          attrib={'stroke-width':'1' if y==177 else '1.4'})
        ET.SubElement(voice.layer,NS+'circle',cx='96',cy='137',r='2')
        output=ET.fromstring(voice.draw(0,0,.3,1,12,150))
        dot=next(c for c in output.iter(NS+'circle') if c.get('cy')=='133')
        strokes=[float(line.get('y1')) for line in output.iter(NS+'line') if line.get('stroke-width')=='1.4']
        self.assertEqual(strokes,[138,143,148])
        self.assertLess(float(dot.get('cy'))+float(dot.get('r')),min(strokes)-.7)
        lyric_band=[e.tag for e in output.iter() if 'data-lyric-band' in e.attrib]
        self.assertCountEqual(lyric_band,[NS+'text',NS+'line'])

    def test_four_bars_continue_across_section_boundary(self):
        blocks=[dict(name='主歌',starts=[0],length=6),dict(name='一房',starts=[6],length=2)]
        bars=[dict(start_tick=1440*i,end_tick=1440*(i+1),meter=[3,4]) for i in range(8)]
        score=dict(blocks=blocks,measures=[dict(grips=[],notes=[])]*8)
        rows=rendered_rows([0,1],score,bars,[vocal_measure()]*8,[set()]*8,550)
        self.assertEqual([[(i,a,plan[0]) for i,a,plan in row] for row in rows],
                         [[(0,0,5)],[(0,5,6),(1,0,2)]])

    def test_only_original_grace_is_small_and_raised(self):
        measure = vocal_measure()
        layer = ET.fromstring(measure.draw(0, 0, .3, 1, 12, 150))
        grace, main, short = list(layer.iter(NS+'g'))[1:]
        small, normal, following = (group.find(NS+'text') for group in (grace, main, short))
        self.assertEqual([t.get('font-size') for t in (small, normal, following)], ['19','28','28'])
        self.assertLess(float(small.get('x')), float(normal.get('x')))
        self.assertLess(float(small.get('y')), float(normal.get('y')))
        self.assertEqual(normal.get('y'), following.get('y'))
        self.assertAlmostEqual(float(following.get('x'))-float(normal.get('x')), 48)
        self.assertEqual(float(grace.find(NS+'circle').get('cy')), 62)
        self.assertEqual(float(grace.find(NS+'line').get('y1')), 95)
        self.assertEqual(len(list(layer.iter(NS+'path'))), 1)
        self.assertEqual(layer.find(".//*[@data-lyric='1']").text, '得')

    def test_wrap_before_changing_note_size(self):
        measure = vocal_measure()
        block = dict(name='副歌', starts=[0], length=2)
        form = dict(measures=[dict(grips=[], notes=[{'at':60}])]*2)
        bars = [dict(start_tick=i*1440, end_tick=(i+1)*1440, meter=[3,4]) for i in range(2)]
        with self.assertRaisesRegex(ValueError, '完整小节'):
            four_bar_rows([0], {**form, 'blocks':[block]}, bars, [measure]*2, [set()]*2, 550)

    def test_close_sung_notes_use_space_within_the_beat(self):
        voice = vocal_measure()
        guitar = dict(notes=[{'at':240}], grips=[])
        positions = place_subdivisions([voice],guitar,1440,480,.08)
        self.assertEqual([positions[t] for t in (0,240,480)],[0,19.2,38.4])
        self.assertGreater(positions[60],60*.08)
        block = dict(name='副歌', starts=[0,3], length=3)
        bars = [dict(start_tick=i*1440,end_tick=(i+1)*1440,meter=[3,4]) for i in range(6)]
        rows = rendered_rows([0],dict(blocks=[block],measures=[guitar]*6),bars,[voice]*6,[set()]*6,550)
        self.assertEqual([(a,plan[0]) for row in rows for _,a,plan in row],[(0,3)])

    def test_one_measure_ending_shares_the_system_with_the_previous_section(self):
        voice = vocal_measure()
        bars = [dict(start_tick=i*1440,end_tick=(i+1)*1440,meter=[3,4]) for i in range(4)]
        blocks = [dict(name='主歌',starts=[0],length=3),dict(name='结尾',starts=[3],length=1)]
        score = dict(blocks=blocks,measures=[dict(grips=[],notes=[])]*4)
        row, = rendered_rows([0,1],score,bars,[voice]*4,[set()]*4,550)
        self.assertEqual([(k,a,plan[0]) for k,a,plan in row],[(0,0,3),(1,0,1)])

    def test_redistribute_the_last_two_bars_before_starting_a_short_row(self):
        voice = vocal_measure()
        guitar = dict(grips=[],notes=[])
        for count,expected in [(8,[5,3]),(10,[6,4]),(14,[6,5,3])]:
            with self.subTest(count=count):
                bars = [dict(start_tick=i*1440,end_tick=(i+1)*1440,meter=[3,4]) for i in range(count)]
                score=dict(blocks=[dict(name='主歌',starts=[0],length=count)],measures=[guitar]*count)
                rows=rendered_rows([0],score,bars,[voice]*count,[set()]*count,550)
                self.assertEqual([sum(plan[0]-a for _,a,plan in row) for row in rows],expected)
                for row in rows:
                    self.assertAlmostEqual(sum(plan[-1] for _,_,plan in row)+4*(len(row)-1),550)
