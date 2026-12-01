import unittest

from HTML.printing.performance_route import ReadingRoute, four_bar_form
from HTML.printing.performance_signs import StaffSigns, read_signs


def form(names, sequence):
    blocks=[dict(name=name,starts=[],length=1) for name in names]
    steps=[]
    for bar,i in enumerate(sequence):
        steps.append(dict(block=i,visit=len(blocks[i]['starts'])))
        blocks[i]['starts'].append(bar)
    return dict(blocks=blocks,route=steps)


class PerformanceRouteTests(unittest.TestCase):
    def test_symbolic_endings_with_two_returns_and_third_pass_coda(self):
        score=form(['','主歌','','副歌','','','副歌后半','',''],[0,1,2,3,4,1,5,3,6,7,3,6,8])
        route=ReadingRoute(score)
        signs=StaffSigns(route)
        self.assertEqual(signs.commands[2],[('to-segno',1,[],3)])
        self.assertEqual(signs.commands[4],[('repeat',0,[],1)])
        self.assertEqual(signs.commands[6],[('coda',1,[3],8)])
        self.assertEqual(signs.commands[7],[('segno',1,[],3)])
        jumps=[dict(kind=kind,number=n,visits=visits,target=dst,part=p)
               for p,commands in signs.commands.items() for kind,n,visits,dst in commands]
        landmarks=[dict(kind=kind,number=n,part=p) for p,markers in signs.targets.items() for kind,n in markers]
        endings={p:v for p,(_,v) in signs.houses.items()}
        self.assertEqual(read_signs(route.order,endings,landmarks,jumps,len(route.steps)),route.steps)
        jumps[0]['target']=8
        with self.assertRaises(ValueError):
            read_signs(route.order,endings,landmarks,jumps,len(route.steps))

    def test_straight_through_score_needs_no_jump(self):
        route=ReadingRoute(form([''],[0]))
        signs=StaffSigns(route)
        self.assertFalse(signs.commands[0])
        self.assertEqual(read_signs([0],{},[],[],1),[(0,0)])

    def test_share_first_bar_of_two_exits_only_when_the_sound_matches(self):
        blocks=[dict(name='主歌',starts=[0,3],length=1),dict(name='一房',starts=[1],length=2),
                dict(name='二房',starts=[4],length=2)]
        route=[dict(block=i,visit=v) for i,v in [(0,0),(1,0),(0,1),(2,0)]]
        bars=[dict(start_tick=i*1440,end_tick=(i+1)*1440,meter=[3,4]) for i in range(6)]
        measures=[dict(notes=[],grips=[]) for _ in bars]
        score=dict(blocks=blocks,route=route,measures=measures)
        result=four_bar_form(score,bars,[2]*6)
        self.assertEqual([(b['starts'],b['length']) for b in result['blocks']],[([0,3],2),([2],1),([5],1)])
        self.assertEqual(blocks[0]['length'],1)
        self.assertIs(four_bar_form(score,bars,[2,2,2,2,3,3]),score)
        note=dict(at=0,string=1,fret=0,length=1450)
        measures[0]['notes']=[note]
        self.assertIs(four_bar_form(score,bars,[2]*6),score)
        measures[3]['notes']=[note]
        measures[4]['notes']=[dict(note,length=240)]
        self.assertIs(four_bar_form(score,bars,[2]*6),score)

    def test_endings_belong_next_to_their_section(self):
        score=form(['','主歌','','副歌','','','副歌后半','',''],[0,1,2,3,4,1,5,3,6,7,3,6,8])
        route=ReadingRoute(score,review={'bridge_before_last_chorus':True,'last_chorus_is_climax':True})
        self.assertEqual(route.order,[0,1,2,5,3,4,6,7,8])
        self.assertEqual(route.houses[6],(3,'二房',[2,3]))
        self.assertIn('第2、3遍进副歌二房',route.footer(3))
        self.assertIn('第2遍接桥段',route.footer(6))
        self.assertIn('回副歌唱第3遍（高潮）',route.footer(7))
        self.assertEqual(route.overview(),[['开头','主歌（走一房）','副歌（走一房）'],
                         ['回主歌（走二房）','回副歌（走二房）','桥段'],
                         ['回副歌唱高潮（走二房）','尾声']])

    def test_common_destination_is_not_relabelled_as_an_ending(self):
        route=ReadingRoute(form(['主歌','副歌',''],[0,1,0,2,1]))
        self.assertFalse(route.houses)
        self.assertIsNone(route.climax)
        self.assertEqual(route.exits[1],[0,None])
        self.assertIn('第2遍结束',route.footer(1))

    def test_single_block_has_one_unambiguous_exit(self):
        route=ReadingRoute(form([''],[0]))
        self.assertEqual(route.names,['全曲'])
        self.assertEqual(route.overview(),[['全曲']])
        self.assertEqual(route.exits[0],[None])

    def test_reprise_of_the_opening_is_not_a_first_ending(self):
        route=ReadingRoute(form(['','副歌',''],[0,1,0,1,2]))
        self.assertFalse(route.houses)
        self.assertEqual(route.order,[0,1,2])
        self.assertEqual(route.overview()[0],['开头','副歌'])
