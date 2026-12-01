"""Recording-independent transcription and playback-boundary regressions."""
import unittest
from listening_meter_groups import compound_regions, regroup
from listening_meter_projection import boundaries


def bar(n, start, end, meter):
    return dict(number=n, start_seconds=start, end_seconds=end, start_tick=int(start*960),
                end_tick=int(end*960), meter=meter, pickup=False)


class GroupingTests(unittest.TestCase):
    def test_only_unsupported_subgroups_are_paired(self):
        rows=[bar(1,0,2,[6,8]),bar(2,2,3,[3,4]),bar(3,3,4,[3,4]),bar(4,4,6,[6,8])]
        policy=dict(from_meter=[3,4],meter=[6,8],notation_scale=.5)
        ops=compound_regions(rows,policy,[dict(start=4,end=6)])
        self.assertEqual([(o['old_time'],o['end_time']) for o in ops],[(2,4)])
        result=regroup(rows,ops[0])
        self.assertEqual([(b['start_seconds'],b['end_seconds']) for b in result],[(0,2),(2,4),(4,6)])
        self.assertTrue(all(b['meter']==[6,8] for b in result))
        with self.assertRaises(ValueError):
            compound_regions(rows,policy,[dict(start=2,end=4)])

    def test_half_length_bars_share_the_original_pulse_grid(self):
        rows=[bar(1,0,2,[2,4]),bar(2,2,6,[4,4])]
        result=regroup(rows,dict(kind='split_bars',old_time=2,end_time=6,from_meter=[4,4],meter=[4,8]))
        self.assertEqual([b['end_tick']-b['start_tick'] for b in result],[1920]*3)
        self.assertEqual(result[0],rows[0])

    def test_free_intro_with_and_without_permission_to_leave_blank(self):
        rows=[bar(1,0,2,[4,4]),bar(2,2,4,[4,4]),bar(3,4,6,[4,4])]
        op=dict(kind='free_intro',old_time=0,end_time=4)
        self.assertEqual(regroup(rows,dict(op,cue_only=True)),[rows[-1]])
        detailed=regroup(rows,op)
        self.assertTrue(detailed[0]['unmetered_intro'])
        self.assertEqual(detailed[0]['end_tick'],rows[2]['start_tick'])

    def test_guitar_attack_wins_over_nearest_abstract_grid(self):
        rows=[bar(i+1,2*i,2*i+2,[4,4]) for i in range(4)]
        clock=[dict(quarter=i,seconds=i/2) for i in range(17)]
        dst=boundaries(rows,clock,0,[dict(kind='anchor',printed_bar=2,old_time=2.,downbeat=2.38,performed_tick=2280)],7680)
        self.assertEqual(dst[1]['start_tick'],2280)


if __name__=='__main__':
    unittest.main()
