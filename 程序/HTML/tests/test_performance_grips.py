import unittest

from HTML.printing.performance import grip_changes, grip_windows, row_charts, four_bar_rows, fit_row, diagram


def changes_for(form, bars, harmony=(), capo=2):
    windows = grip_windows(form, bars, {'capo_fret': capo}, harmony)
    return grip_changes(form, bars, windows)


def rendered_rows(*args):
    return [row for row, voices in four_bar_rows(*args)]


def measure(name=None, fret=2):
    grip = dict(name=name, capo=2, frets={'4': fret}, barre=None)
    return {'grips': [{'at': 0, 'grip': grip}] if name else []}


class InlineGripTests(unittest.TestCase):
    def charts(self, measures, starts, length, begin=0, harmony=()):
        form = {'measures': measures}
        bars = [dict(start_tick=i*1440, end_tick=(i+1)*1440) for i in range(len(measures))]
        block = dict(name='主歌', starts=starts, length=length)
        return row_charts(block, begin, length, form, bars, changes_for(form, bars, harmony))[0]

    def test_continued_grip_across_lines_and_silence(self):
        measures = [measure('D'), measure(), measure('D'), measure('D', 4)]
        # A bar without a new fingering may still sustain the previous chord.
        harmony = [dict(name='D', start_tick=0, end_tick=4*1440)]
        charts = self.charts(measures, [0], 4, begin=2, harmony=harmony)
        self.assertEqual([(i, h['frets']) for i, at, h, caption, x, level in charts], [(3, {'4': 4})])

    def test_grip_is_printed_again_after_an_actual_rest(self):
        measures = [measure('D'), measure(), measure('D')]
        charts = self.charts(measures, [0], 3, begin=2)
        self.assertEqual([(i, at) for i, at, *_ in charts], [(2, 0)])

    def test_row_takes_following_section_and_keeps_all_diagrams_on_one_level(self):
        class Silent:
            sung=False
            main_x={}
            bounds=[]
            separations=[]
        bars=[dict(start_tick=1920*i,end_tick=1920*(i+1),meter=[4,4]) for i in range(8)]
        blocks=[dict(name='',starts=[0],length=3),dict(name='',starts=[3],length=5)]
        measures=[measure('C' if i%2==0 else 'G') for i in range(8)]
        for m in measures:
            m['notes']=[]
        form=dict(measures=measures,blocks=blocks,align_staff_ends=True)
        changes=changes_for(form, bars)
        rows=rendered_rows([0,1],form,bars,[Silent()]*8,changes,550)
        self.assertEqual([sum(fit[0]-a for _,a,fit in row) for row in rows],[5,3])
        self.assertEqual([(k,a,fit[0]) for k,a,fit in rows[0]],[(0,0,3),(1,0,2)])
        measures[0]['grips'].append({'at':480,'grip':measures[1]['grips'][0]['grip']})
        changes=changes_for(form, bars)
        args=(blocks[0],0,1,form,bars,[Silent()]*8,changes)
        self.assertIsNone(fit_row(*args,125,flexible=True))
        fit=fit_row(*args,300,flexible=True)
        self.assertIsNotNone(fit)
        _,inset,tail,_,cols,width=fit
        diagrams=row_charts(blocks[0],0,1,form,bars,changes,inset,tail,width,cols)[0]
        self.assertEqual(len(diagrams),2)
        self.assertEqual([d[-1] for d in diagrams],[0,0])
        self.assertGreater(diagrams[1][-2]-diagrams[0][-2],30)

    def test_different_entry_to_shared_bar_gets_visit_label(self):
        measures = [measure('G'), measure('G'), measure('A'), measure('G')]
        charts = self.charts(measures, [1, 3], 1)
        self.assertEqual(len(charts), 1)
        self.assertEqual(charts[0][3], '第2遍')

    def test_every_visit_inherits_without_reprinting(self):
        self.assertEqual(self.charts([measure('G')]*4, [1, 3], 1), [])


    def test_right_hand_density_and_high_position_do_not_distort_the_grip(self):
        from xml.etree import ElementTree as ET
        from types import SimpleNamespace
        silent=SimpleNamespace(sung=False,main_x={},bounds=[],separations=[])
        n=7
        blocks=[dict(name='主歌',starts=[0],length=n)]
        bars=[dict(start_tick=1920*i,end_tick=1920*(i+1),meter=[4,4]) for i in range(n)]
        # Each row lists the sounding strings from the first string down.
        for chord,positions,step in [('C',[0,1,0,2,3],960), ('Cmaj7',[0,0,0,2,3],480),
                                     ('E♭m',[6,7,8,8,6],120)]:
            with self.subTest(chord=chord,step=step):
                parts=[]
                for i in range(n):
                    grip=dict(name=chord,capo=0,frets={str(j+1):f for j,f in enumerate(positions)},barre=None)
                    notes=[dict(at=t,string=(t//step)%3+1,fret=positions[(t//step)%3]) for t in range(0,1920,step)]
                    parts.append(dict(grips=[dict(at=0,grip=grip)],notes=notes))
                form=dict(measures=parts,blocks=blocks)
                layout=rendered_rows([0],form,bars,[silent]*n,changes_for(form, bars, capo=0),550)
                self.assertEqual(sorted(sum(fit[0]-a for _,a,fit in row) for row in layout),[3,4])
                root=ET.fromstring(diagram(grip,55,10,1,0,''))
                strings=[float(e.get('x1')) for e in root.iter('line') if e.get('stroke-width')=='0.45']
                self.assertEqual(max(strings)-min(strings),25.)
                self.assertEqual([e.text for e in root.iter('text') if e.get('class')=='chord'],[chord])
