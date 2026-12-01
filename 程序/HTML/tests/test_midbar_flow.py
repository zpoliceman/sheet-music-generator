import unittest
from copy import deepcopy
from collections import Counter
from HTML.printing.flow import safe_cuts,partition,split_bar
from HTML.printing.notation import node,NS
from HTML.printing.engine import collect_semantics,rhythm,actions


def fixture(rest=False):
    notes=[{'id':f'n{i}','start_tick':i*480,'end_tick':(i+1)*480,'string':1,'fret':i} for i in range(4)]
    events=([{'id':'rest0','start_tick':0,'duration_ticks':1920,'pitch_midi':None}]
            if rest else [{'id':f'v{i}','start_tick':i*480,'duration_ticks':480,'pitch_midi':60+i} for i in range(4)])
    layer=node('svg',data_source_measure=1)
    c0=node('g',data_start_tick=0,data_end_tick=1440);c1=node('g',data_start_tick=1440,data_end_tick=1920)
    unit={'number':1,'display_number':1,'time_duration':1920,'time_scale':1.,'width':1920.,'time_start':0,'time_end':1920,
          'row_left_gutter':60.,'row_right_gutter':30.,'bands':{},'clock_points':{i*100.:i*480 for i in range(4)},
          'voices':[layer],'variants':[],'volta_spans':[],
          'charts':[{'key':'C','node':c0},{'key':'G','node':c1}]}
    context={'project':{'arrangements':{'guitar':{'notes':notes}},'accepted_vocal_project':{'events':events,'timing':{}}},
             'timeline':[{'start_tick':0,'end_tick':1920}]}
    return unit,context


def draw(unit,charts,width):
    root=node('svg',width=width,height=450,viewBox=f'0 0 {width} 450',data_time_axis='guitar-uniform',data_pixels_per_tick=1)
    g=node('g',transform='translate(96,0)',data_print_measure=1,data_time_start_tick=0,data_time_end_tick=1920,data_bar_width=1920)
    root.append(g)
    for name,start,end in [('C',0,1440),('G',1440,1920)]:
        chord=node('g',transform=f'translate({start},30)',data_inline_chart='true',data_chart_key=name,data_start_tick=start)
        chord.append(node('text',name,x=0,y=20,font_size=24,text_anchor='middle',data_chord_label='true'))
        chord.append(node('circle',cx=0,cy=55,r=3,class_='pressed-string'))
        chord[-1].set('class','pressed-string');g.append(chord)
    tab=node('g',transform='translate(0,120)',data_shared_tab='true');g.append(tab)
    for y in range(0,111,22):tab.append(node('line',x1=0,x2=1920,y1=y,y2=y,class_='tab-string-line'));tab[-1].set('class','tab-string-line')
    for i in range(4):
        n=node('g',data_note_id=f'n{i}',data_start_tick=i*480,data_string=1,data_fret=i)
        n.append(node('text',str(i),x=i*480,y=0,font_size=26,font_family='Arial',text_anchor='middle'));tab.append(n)
        tab.append(node('line',x1=i*480,x2=i*480,y1=10,y2=140,data_rhythm_tick=i*480,data_rhythm_duration=480,data_flags=0))
    arrow=node('g',data_action_kind='strum',data_action_id='a960',data_note_ids='n2',data_strings='1,6',data_direction='down')
    arrow.append(node('line',x1=960,x2=960,y1=110,y2=0,class_='strum-shaft'));arrow[-1].set('class','strum-shaft')
    arrow.append(node('polyline',points='955,8 960,0 965,8',class_='strum-head'));arrow[-1].set('class','strum-head');tab.append(arrow)
    voice=node('svg',x=0,y=260,width=1920,height=120,viewBox='0 0 1920 120',data_vocal_pass=1);g.append(voice)
    if charts.get('rest'):
        events=[('rest0',0,'0')]
    else:events=[(f'v{i}',i*480,str(i+1)) for i in range(4)]
    for event,tick,label in events:
        glyph=node('g',data_event_id=event,data_part=0,data_start_tick=tick,data_grace='false');glyph.set('class','vocal-time-glyph');glyph.append(node('text',label,x=tick,y=40,font_size=28));voice.append(glyph)
    voice.append(node('text','不裁开',x=960,y=90,font_size=26,text_anchor='middle'))
    g.append(node('path',d='M 400 285 Q 900 230 1500 285',stroke='#111',fill='none'))
    g.append(node('g',data_print_marker='repeat_start'))
    g.append(node('g',data_print_marker='repeat_end'))
    for char,y in zip('TAB',(145,175,205)):root.append(node('text',char,x=17,y=y,font_size=21))
    for y in range(120,231,22):root.append(node('line',x1=0,x2=96,y1=y,y2=y))
    root.append(node('line',x1=0,x2=0,y1=120,y2=390))
    return root,450,[]


class MidbarTests(unittest.TestCase):
    def test_only_real_beat_boundaries_without_sounding_notes_are_allowed(self):
        u,c=fixture();c['project']['arrangements']['guitar']['notes']=[{'id':'held','start_tick':0,'end_tick':1440}]
        allowed,rejected=safe_cuts(u,c);self.assertEqual(allowed,[1440]);self.assertEqual([x['tick'] for x in rejected],[480,960])
    def test_unbroken_long_voice_note_is_not_cut_to_force_a_pass(self):
        u,c=fixture();c['project']['accepted_vocal_project']['events']=[{'id':'held_voice','start_tick':0,'duration_ticks':1920,'pitch_midi':60}]
        before=deepcopy(c);result,audit=split_bar(u,{},756,draw,26,c)
        self.assertIsNone(result);self.assertEqual(audit['reason'],'no_cut_avoids_sounding_notes');self.assertEqual(c,before)
    def test_tied_printed_pieces_do_not_hide_one_sustained_source_note(self):
        u,c=fixture();c['project']['accepted_vocal_project']['quantized_notes']=[{'id':'one_long_source_note','start_tick':0,'end_tick':1920,'grace':False}]
        cuts,rejected=safe_cuts(u,c);self.assertEqual(cuts,[])
        self.assertTrue(all(any(kind=='vocal_source_note' for kind,identity in row['notes']) for row in rejected))
    def test_actual_drawings_preserve_words_diagrams_notes_rhythm_and_strums(self):
        u,c=fixture();result,audit=split_bar(u,{},756,draw,26,c);self.assertIsNotNone(result)
        rows,font=result;self.assertEqual([(r['start'],r['end']) for r in audit['ranges']],[(0,960),(960,1920)])
        self.assertGreaterEqual(font*26*.75,8.7);self.assertEqual(len(rows),2)
        roots=[r[0] for r in rows]
        self.assertEqual(sum(collect_semantics(r)[0].total() for r in roots),4)
        self.assertEqual(sum(rhythm(r).total() for r in roots),4)
        self.assertEqual(sum(actions(r).total() for r in roots),1)
        self.assertEqual(sum(1 for r in roots for e in r.iter() if e.get('data-inline-chart')),2)
        self.assertEqual(sum(1 for r in roots for e in r.iter() if e.get('data-continuation-chart')),0)
        self.assertEqual(sum((e.text or '')=='不裁开' for r in roots for e in r.iter()),1)
        self.assertEqual([r.get('data-pixels-per-tick') for r in roots],['1.0','1.0'])
        self.assertEqual([sum(e.get('data-print-marker')=='repeat_start' for e in r.iter()) for r in roots],[1,0])
        self.assertEqual([sum(e.get('data-print-marker')=='repeat_end' for e in r.iter()) for r in roots],[0,1])
        self.assertTrue(all(root.find(NS+'defs') is not None for root in roots))
    def test_full_bar_rest_keeps_its_time_and_continuation_is_visible(self):
        u,c=fixture(rest=True);result,audit=split_bar(u,{'rest':True},756,draw,26,c)
        rows,font=result;self.assertEqual(sum(collect_semantics(r[0])[1].total() for r in rows),1)
        self.assertTrue(audit['ranges'][1]['rest_continuations'])
        self.assertTrue(any('休止接上行' in (e.text or '') for e in rows[1][0].iter()))
    def test_atom_wider_than_a_page_is_reported_instead_of_clipped(self):
        u,c=fixture();atoms=[{'id':'huge','tick':960,'kind':'glyph','prefix':False,'box':{'left':0,'right':5000}}]
        self.assertIsNone(partition(atoms,u,[480,960,1440],96,756,26))

if __name__=='__main__':unittest.main(verbosity=2)
