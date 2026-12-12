import unittest
from xml.etree import ElementTree as ET

from HTML.printing.performance import chart_half_width, diagram, fit_row, grip_changes, grip_windows, row_charts

class IsolatedPrintVariants(unittest.TestCase):
    def test_chord_labels_hand_positions_and_picking_density(self):
        class Instrumental:
            sung = False
            bounds = separations = ()
            main_x = {}
        # Fresh in-memory measures for every subtest. No editable project is opened.
        shapes = [
            ('C', {'1':0,'2':1,'3':0,'4':2,'5':3}, None),
            ('F#m7', {'1':2,'2':2,'3':2,'4':2,'5':4,'6':2}, [1,6,2]),
            ('Bmaj7/F♯', {'1':2,'2':4,'3':3,'4':4,'5':2,'6':2}, [1,6,2]),
            ('G7sus4', {'1':3,'2':3,'3':5,'4':3,'5':5,'6':3}, [1,6,3]),
            ('E♭m', {'1':6,'2':7,'3':8,'4':8,'5':6}, [1,5,6])]
        for name,frets,barre in shapes:
            for spacing in (480,240,120):
                with self.subTest(shape=name,spacing=spacing):
                    grip=dict(name=name,frets=frets,barre=barre,capo=0)
                    notes=[dict(at=t,fret=frets['1'],string=1,length=spacing) for t in range(0,1920,spacing)]
                    other=dict(name='Am',frets={'1':0,'2':1,'3':2},barre=None,capo=0)
                    bar=dict(grips=[dict(at=0,grip=grip),dict(at=480,grip=other)],notes=notes)
                    form=dict(measures=[bar],align_staff_ends=True)
                    block=dict(name='',starts=[0],length=1)
                    bars=[dict(start_tick=0,end_tick=1920,meter=[4,4])]
                    changes=grip_changes(form, bars, grip_windows(form, bars, {}))
                    fit=fit_row(block,0,1,form,bars,[Instrumental()],changes,360,flexible=True)
                    self.assertIsNotNone(fit)
                    end,inset,tail,_,cols,width=fit
                    marks,scale,_,_=row_charts(block,0,end,form,bars,changes,inset,tail,width,cols)
                    self.assertEqual([m[-1] for m in marks],[0,0])
                    self.assertEqual(sorted(cols[0]),list(range(0,1921,spacing)))
                    for m in marks:
                        self.assertAlmostEqual(m[-2],17+inset+cols[0][m[1]])
                    self.assertGreater(marks[1][-2]-marks[0][-2],sum(chart_half_width(m[2],'') for m in marks))
                    grid=ET.fromstring(diagram(grip,marks[0][-2],10,1,0,''))
                    self.assertEqual(grid.get('aria-label'),name)
                    self.assertEqual(len(grid.findall('circle')),sum(f>0 for f in frets.values()))
                    self.assertEqual(bool(grid.findall("line[@class='barre']")),bool(barre))
                    self.assertIsNone(fit_row(block,0,1,form,bars,[Instrumental()],changes,108,flexible=True))
