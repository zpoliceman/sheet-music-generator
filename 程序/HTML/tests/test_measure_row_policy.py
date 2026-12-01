"""The same row contract applies to regular TAB, repeats and vocal-only exports."""
import unittest

from measure_row_policy import plan_measure_rows, require_three


class MeasureRowPolicyTests(unittest.TestCase):
    def test_complete_score_including_the_last_row(self):
        for count, expected in [(5,[5]),(6,[6]),(7,[4,3]),(8,[5,3]),(9,[6,3]),(10,[6,4]),(12,[6,6])]:
            with self.subTest(count=count):
                rows=plan_measure_rows(count,lambda a,b:(None,0))
                self.assertEqual([b-a for a,b,_ in rows],expected)

    def test_look_ahead_uses_three_at_the_front_if_required(self):
        rows=plan_measure_rows(7,lambda a,b:None if (a,b)==(0,4) else (None,0))
        self.assertEqual([(a,b) for a,b,_ in rows],[(0,3),(3,7)])

    def test_publication_rejects_a_single_or_a_pair_anywhere(self):
        for counts in ([],[4,4,1],[4,2,4],[1,4],[2],[7]):
            with self.subTest(counts=counts), self.assertRaisesRegex(ValueError,'三到六个'):
                require_three(counts)
        with self.assertRaisesRegex(ValueError,'至少三个'):
            plan_measure_rows(12,lambda a,b:None)

    def test_dense_vocal_line_keeps_separate_columns_and_font_sizes(self):
        from types import SimpleNamespace
        from HTML.printing.vocal_columns import vocal_columns,fit_vocal_columns
        xs=[34.,44.,68.]
        box=dict(x=0.,width=140.,beats=[dict(glyphs=[dict(x=x) for x in xs])])
        items=[('text',x,118.,value,28,'#111','middle','bold') for x,value in zip(xs,('1','0','2'))]
        source=list(items)
        scene=SimpleNamespace(items=items,measure_boxes={1:box})
        packed=vocal_columns(scene,compact=True)
        move=fit_vocal_columns(packed,150.,9.)
        self.assertLess(move(34.),move(44.))
        self.assertLess(move(44.),move(68.))
        self.assertAlmostEqual(move(140.)-move(0.),150.)
        self.assertEqual(scene.items,source)
