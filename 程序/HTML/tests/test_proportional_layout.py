"""Time, alignment and music-preservation tests for the print layout."""
import unittest
from copy import deepcopy
from xml.etree import ElementTree as ET
from HTML.printing.proportional import bind_clock,synchronize,mapping,plan_rows
from HTML.printing.notation import node
from HTML.printing.engine import meter_caption,proportional_paper_width, page_music_height, row_gap, row_gap_limit
from HTML.printing.proportional import row_geometry


from HTML.printing.vertical_profile import paginate

def choose_pages(heights):
    return tuple(n for n, gap, trim in paginate(heights,page_music_height(0)-2,page_music_height(1)-2))

class VerticalPageSpacingTests(unittest.TestCase):
    def test_sparse_opening_uses_next_system_even_if_one_is_left(self):
        heights = [196, 201, 277, 276, 201, 201, 228, 205, 202, 201, 201, 239, 190, 153]
        self.assertEqual(choose_pages(heights), (4, 4, 5, 1))

    def test_tall_systems_can_require_three_per_page(self):
        self.assertEqual(choose_pages([310] * 6), (3, 3))
        self.assertLess(row_gap(1, [310] * 3), row_gap_limit([310] * 3))

    def test_short_final_systems_leave_space_below(self):
        self.assertGreater(row_gap(1, [200] * 3), row_gap_limit([200] * 3))
        self.assertLess(row_gap_limit([200] * 3), 100)


class ChordGuideSpacingTests(unittest.TestCase):
    def test_reflow_keeps_the_chart_size_assigned_to_each_measure(self):
        from HTML.printing.proportional import row_chart_scales
        units = [{'charts': [1]}, {'charts': []}, {'variants': [{'charts': [2]}]}]
        original = {0: (2, .50, units[:2]), 2: (3, .47, units[2:])}
        self.assertEqual(row_chart_scales(units, original, .44), [.50, .44, .47])

    def test_grid_compensation_scales_about_chart_center_at_its_beat(self):
        from HTML.printing.layout import inline_chart
        source = node('g')
        source.append(node('text', 'D', x=28, y=40))
        chart = {'name': 'D', 'node': source, 'grip':{'frets':{1:2,2:3,3:2,4:0},'barre':None}}
        instance = {'key': 'D', 'node': source}
        for ratio in (1., .90, .72):
            mark = inline_chart(chart, instance, 95, 24, ratio)
            transform = mark.get('transform')
            self.assertTrue(transform.startswith('translate(95,24)'))
            if ratio == 1:
                self.assertNotIn('scale(', transform)
            else:
                scale = float(transform.partition('scale(')[2].partition(',')[0])
                self.assertAlmostEqual(scale * ratio, 1.)


    def test_close_instrumental_diagrams_reserve_horizontal_space_on_one_line(self):
        ticks=[0,120,960]
        sample=dict(number=1,clock_points={t:t for t in ticks},time_duration=1920,
                    bands={'inline_diagram':{t:(-48,48) for t in ticks}})
        _,_,_,limit=row_geometry([sample])
        self.assertEqual(limit['band'],'inline_diagram')
        self.assertGreaterEqual(limit['pixels_per_tick']*120,96)


def unit(number,start,points,duration=1920):
    tab=node('g',data_shared_tab='true')
    tab.append(node('line',x1=0,x2=1000,y1=337,y2=337,class_='tab-string-line'))
    # Element helper converts underscores; class is a literal SVG attribute.
    tab[0].set('class','tab-string-line')
    for i,(tick,x) in enumerate(points):
        note=node('g',data_note_id=f'n{number}_{i}',data_start_tick=start+tick,data_string=1,data_fret=5)
        note.append(node('text','5',x=x,y=343,font_size=18));tab.append(note)
    return {'number':number,'left':0,'tab':tab,'voices':[],'charts':[],'variants':[]}

def bind(units):
    timeline=[{'start_tick':u.pop('_start'),'end_tick':u.pop('_end')} for u in units]
    for u in units:bind_clock(u,timeline)
    for u in units:u['bands']={'string1':{x:(-12,12) for x in u['clock_points']}}
    synchronize(units)

class TimeLayoutTests(unittest.TestCase):
    def prepare(self,points):
        u=unit(1,0,points);u.update(_start=0,_end=1920);bind([u]);return u

    def test_quarter_eighth_and_sixteenth_have_exact_proportions(self):
        u=self.prepare([(0,42),(120,90),(240,270),(480,330),(960,790)])
        move,_=mapping(u,u['width'])
        q=move(330)-move(42)
        self.assertAlmostEqual(move(270)-move(42),q/2)
        self.assertAlmostEqual(move(90)-move(42),q/4)
        self.assertAlmostEqual(move(790)-move(330),q)

    def test_simultaneous_guitar_and_two_vocal_passes_align(self):
        u=unit(1,0,[(0,42),(480,300)])
        for x in (44,48):
            layer=node('svg',x=0,viewBox='0 0 1000 220')
            glyph=node('g',class_='vocal-time-glyph',data_start_tick=0,data_grace='false');glyph.set('class','vocal-time-glyph')
            glyph.append(node('text','1',x=x,y=118));layer.append(glyph);u['voices'].append(layer)
        u.update(_start=0,_end=1920);bind([u]);move,_=mapping(u,u['width'])
        self.assertAlmostEqual(move(42),move(44));self.assertAlmostEqual(move(42),move(48))

    def test_cross_measure_distance_uses_the_same_scale(self):
        a=unit(1,0,[(0,42),(1440,800)]);b=unit(2,1920,[(0,42),(480,300)])
        a.update(_start=0,_end=1920);b.update(_start=1920,_end=3840);bind([a,b])
        ma,_=mapping(a,a['width']);mb,_=mapping(b,b['width'])
        self.assertAlmostEqual(a['width']+mb(42)-ma(800),mb(300)-mb(42))

    def test_dense_words_expand_all_measures_without_local_warp(self):
        a=unit(1,0,[(0,42),(480,300)]);b=unit(2,1920,[(0,42),(480,300)])
        timeline=[{'start_tick':0,'end_tick':1920},{'start_tick':1920,'end_tick':3840}]
        for u in (a,b):bind_clock(u,timeline);u['bands']={}
        b['bands']={'lyric':{42:(-50,50),300:(-50,50)}}
        synchronize([a,b]);ma,_=mapping(a,a['width']);mb,_=mapping(b,b['width'])
        self.assertGreaterEqual(mb(300)-mb(42),103)
        self.assertAlmostEqual(ma(300)-ma(42),mb(300)-mb(42))

    def test_continued_note_keeps_bar_entry_and_source_identity(self):
        u=unit(2,1920,[(-480,42),(480,300)]);u['tab'][1].set('data-continuation','true')
        original=ET.tostring(u['tab'])
        bind_clock(u,[{'start_tick':0,'end_tick':1920},{'start_tick':1920,'end_tick':3840}])
        self.assertEqual(u['clock_points'][42],0)
        self.assertEqual(ET.tostring(u['tab']),original)

    def test_full_bar_rest_retains_its_duration(self):
        u=unit(1,0,[]);layer=node('svg',x=0,viewBox='0 0 1000 220')
        g=node('g',data_start_tick=0,data_grace='false');g.set('class','vocal-time-glyph');g.append(node('text','0',x=42,y=118));layer.append(g);u['voices']=[layer]
        u.update(_start=0,_end=1920);bind([u]);move,_=mapping(u,u['width'])
        self.assertAlmostEqual(move(1000)-move(42),1920*u['time_scale'])

    def test_grace_symbol_keeps_local_offset_not_new_time_column(self):
        u=unit(1,0,[(0,42),(480,300)]);layer=node('svg',x=0,viewBox='0 0 1000 220')
        g=node('g',data_start_tick=0,data_grace='true');g.set('class','vocal-time-glyph');g.append(node('text','2',x=30,y=100));layer.append(g);u['voices']=[layer]
        u.update(_start=0,_end=1920);bind([u]);move,_=mapping(u,u['width'])
        self.assertNotIn(30,u['clock_points']);self.assertAlmostEqual(move(30),move(42)-12)

    def test_variant_times_use_the_variant_source_measure(self):
        u=unit(1,0,[(0,42),(480,300)]);other=unit(3,3840,[(120,100),(480,300)])['tab']
        u['variants']=[{'tab':other,'offset':0,'source_measure':3,'charts':[]}]
        # Give the variant a distinct column to avoid a deliberately conflicting source.
        u['tab'][2][0].set('x','320')
        bind_clock(u,[{'start_tick':0,'end_tick':1920},{'start_tick':1920,'end_tick':3840},{'start_tick':3840,'end_tick':5760}])
        self.assertEqual(u['clock_points'][100],120)

    def test_inconsistent_time_columns_fail_clearly(self):
        u=unit(1,0,[(0,42),(480,42)])
        with self.assertRaisesRegex(ValueError,'同一源坐标'):bind_clock(u,[{'start_tick':0,'end_tick':1920}])

    def test_independent_measure_stretch_is_rejected(self):
        u=self.prepare([(0,42),(480,300)])
        with self.assertRaisesRegex(ValueError,'不能单独拉伸'):mapping(u,u['width']+50)

    def test_printed_meter_uses_recorded_meter_not_fixed_four_four(self):
        self.assertEqual(meter_caption({'timing':{'meter':[3,4]}}),'3/4')
        self.assertEqual(meter_caption({'timing':{'meter':[6,8]}}),'6/8')

    def test_dense_content_reports_width_without_changing_a4(self):
        units=[{'width':3500.,'row_left_gutter':70.,'row_right_gutter':70.}]
        width,minimum=proportional_paper_width(units)
        self.assertEqual(width,210);self.assertGreater(minimum,210)
        self.assertEqual(proportional_paper_width(units,210)[0],210)

    def test_only_symbols_reaching_the_row_edges_increase_the_gutters(self):
        u = self.prepare([(0, 42), (960, 360), (1860, 800)])
        u['bands'] = {'chart': {42: (-48, 20), 360: (-68, 68), 800: (-20, 36)}}
        scale = synchronize([u])
        self.assertEqual(u['row_left_gutter'], 54)
        self.assertAlmostEqual(u['row_right_gutter'], 36 + 6 - 60 * scale)
        synchronize([u], reserve_internal_edges=True)
        self.assertEqual((u['row_left_gutter'], u['row_right_gutter']), (74, 74))

    def test_wide_symbol_in_the_middle_does_not_force_a_line_break(self):
        bars = [self.prepare([(960, 300)]) for _ in range(3)]
        for u in bars:
            u['bands'] = {'chart': {300: (-58, 58)}}
        rows, spans, scales = plan_rows(bars, {}, 390, lambda *args: None, 26)
        self.assertEqual(spans, [(0, 3)])
        self.assertGreaterEqual(scales[0] * 26 * .75, 8.7)

    def test_all_rows_including_the_last_fill_the_printed_width(self):
        bars = [self.prepare([(0, 42), (480, 300)]) for _ in range(8)]
        for u in bars:
            u['time_duration'] = 1680
        def inspect(row, charts, width):
            used = 36 + row[0]['row_left_gutter'] + row[0]['row_right_gutter']
            return used + sum(u['width'] for u in row), width
        rows, spans, _ = plan_rows(bars, {}, 395, inspect, 26)
        self.assertEqual(spans, [(0, 5), (5, 8)])
        self.assertAlmostEqual(rows[0][0], rows[0][1])
        self.assertAlmostEqual(rows[1][0], rows[1][1])
        for bar in bars:
            xmap, _ = mapping(bar,bar['width'])
            positions=[xmap(x) for x in sorted(bar['clock_points'],key=bar['clock_points'].get)]
            self.assertTrue(all(b>a for a,b in zip(positions,positions[1:])))

    def test_crowded_vocal_rest_can_share_a_row_while_guitar_attacks_stay_on_time(self):
        left = self.prepare([(0,42), (480,200), (600,270), (630,305), (720,370), (960,530)])
        right = self.prepare([(0,42), (480,200)])
        left['clock_evidence'] = [
            {'kind': 'vocal_or_rest' if t in (600,630) else 'guitar_rhythm', 'tick':t}
            for t in left['clock_points'].values()]
        left['bands'] = {'voice0_note': {x:(-10,10) for x in left['clock_points']}}
        source = dict(left['clock_points'])
        bars = [left, right, deepcopy(right)]
        _, spans, _ = plan_rows(bars, {}, 756, lambda *args: None, 26)
        self.assertEqual(spans, [(0,3)])
        self.assertEqual(bars[0]['clock_points'], source)
        xmap, _ = mapping(bars[0],bars[0]['width'])
        self.assertGreaterEqual(xmap(305)-xmap(270),20.+1.2)
        self.assertEqual(sorted(source,key=source.get),sorted(source,key=xmap))

    def test_crowded_synchronous_attacks_never_move_to_fit_two_bars(self):
        left = self.prepare([(0,42), (600,270), (630,305)])
        right = self.prepare([(0,42), (480,200)])
        with self.assertRaisesRegex(ValueError,'完整小节'):
            plan_rows([left,right], {}, 810, lambda *args: None, 26)

    def test_rebalance_rows_before_a_dense_bar(self):
        bars = [self.prepare([(0, 42), (480, 300)]) for _ in range(6)]
        # A full six-bar line may fit after applying the permitted lyric width adjustment.
        bars[-1]['bands'] = {'lyric': {42: (-116, 116), 300: (-116, 116)}}
        rows, spans, _ = plan_rows(bars, {}, 530, lambda *args: None, 26)
        self.assertEqual([end - start for start, end in spans], [6])

    def test_redistribute_seven_bars_without_leaving_two_at_the_end(self):
        bars = [self.prepare([(0, 42), (480, 300)]) for _ in range(7)]
        _, spans, _ = plan_rows(bars, {}, 535, lambda *args: None, 26)
        self.assertEqual(sorted(b-a for a,b in spans), [3, 4])

    def test_dense_words_stay_over_their_own_notes_and_do_not_touch(self):
        from HTML.printing.vocal_spacing import fit_words
        u = self.prepare([(0,42),(120,300),(600,800)])
        u['bands'] = {'voice0_lyric': {42:(-25,25),300:(-25,25),800:(-12,12)}}
        old = deepcopy(u['bands'])
        revised, = fit_words([u], .25)
        labels = revised['bands']['voice0_lyric']
        self.assertLessEqual(labels[42][1]+3, 30+labels[300][0]+.0001)
        self.assertEqual(labels[800], old['voice0_lyric'][800])
        self.assertTrue(all(lo < 0 < hi for lo,hi in labels.values()))
        self.assertEqual(u['bands'],old)
        self.assertEqual(revised['clock_points'],u['clock_points'])

    def test_barline_has_space_between_notes_on_different_staves(self):
        from HTML.printing.proportional import barline_offset
        left = self.prepare([(1800, 800)])
        right = self.prepare([(0, 42)])
        left['barline_ink'] = [(1800, -13, 13)]
        right['barline_ink'] = [(0, -12, 12)]
        left['markers'] = [{'kind': 'repeat_end'}]
        scale = synchronize([left, right])
        x = barline_offset(left, right, scale)
        self.assertGreaterEqual(x - (-120 * scale + 13), 17 - .001)
        self.assertGreaterEqual(-12 - x, 2.5 - .001)

    def test_each_internal_barline_is_drawn_once_on_both_staves(self):
        from HTML.printing.layout import prepare_reference, make_reference_row
        from HTML.printing.notation import NS
        bars = [self.prepare([(0, 42), (1800, 800)]) for _ in range(2)]
        for i, u in enumerate(bars):
            layer = node('svg', x=0, viewBox='0 0 1000 220', data_vocal_pass=1)
            for x in (0, 1000):
                layer.append(node('line', x1=x, x2=x, y1=88, y2=180))
                u['tab'].append(node('line', x1=x, x2=x, y1=332, y2=432))
            u.update(number=i+1, voices=[layer], pickup=False, display_number=i+1,
                     block={'canonical_first':1, 'occurrences':[{'first':1}]},
                     pickup_offset=0, markers=[], extras=[], volta_spans=[], meter=[4,4], show_meter=False)
            prepare_reference(u, {})
        synchronize(bars)
        root, _, _ = make_reference_row(bars, {}, 2500)
        measures = [e for e in root if e.get('data-print-measure')]
        for staff in ('tab', 'vocal'):
            positions = [[float(e.get('x1')) for e in m.iter() if e.get('data-barline') == staff] for m in measures]
            self.assertEqual([len(v) for v in positions], [2, 1])
            if staff == 'tab':
                expected = positions
            else:
                self.assertEqual(positions, expected)
        for m in measures:
            tab = next(e for e in m if e.get('data-shared-tab'))
            self.assertFalse(any(e.get('x1') == e.get('x2') and e.get('stroke-width') is None
                                 for e in tab.findall(NS+'line') if e.get('data-rhythm-tick') is None))
        self.assertLess(expected[0][-1], bars[0]['width'])

    def test_vocal_barline_stops_above_lyrics_and_keeps_other_strokes(self):
        from HTML.printing.barlines import replace_vocal_barlines
        svg = node('svg')
        for edge in (0, 400, 400, 800):
            svg.append(node('line', x1=edge, x2=edge, y1=88, y2=180))
        underline = node('line', x1=21, x2=40, y1=142, y2=142)
        svg.append(underline)
        replace_vocal_barlines(svg, (0, 400, 800))
        self.assertIn(underline, list(svg))
        self.assertEqual([(e.get('x1'), e.get('y2')) for e in svg if e.get('data-barline')],
                         [('0','143'), ('400','143'), ('800','143')])

    def test_failed_row_plan_does_not_leave_partial_geometry(self):
        units=[self.prepare([(0,42),(480,300)])]
        before=(units[0]['width'],units[0]['time_scale'],dict(units[0]['positions']))
        with self.assertRaisesRegex(ValueError,'完整小节'):
            plan_rows(units,{},40,lambda *args:(None,20,[]),26)
        self.assertEqual((units[0]['width'],units[0]['time_scale'],units[0]['positions']),before)

    def test_grace_octave_dot_and_short_stroke_follow_the_actual_main_note(self):
        from HTML.printing.layout import prepare_reference,make_reference_row
        from HTML.printing.notation import NS
        u=unit(1,0,[(0,42),(450,250),(480,300)])
        layer=node('svg',x=0,viewBox='0 0 1000 220')
        for tick,x,grace in [(450,250,False),(480,265,True),(480,300,False)]:
            g=node('g',data_start_tick=tick,data_grace=str(grace).lower());g.set('class','vocal-time-glyph')
            g.append(node('text','2',x=x,y=106 if grace else 118,font_size=19 if grace else 28));layer.append(g)
        layer.append(node('circle',cx=265,cy=125,r=2))
        layer.append(node('line',x1=256,x2=274,y1=133,y2=133))
        u['voices']=[layer];u.update(_start=0,_end=1920);bind([u]);prepare_reference(u,{})
        g=next(g for g in layer.iter(NS+'g') if g.get('data-grace')=='true')
        self.assertEqual(float(g.find(NS+'text').get('y')),70)
        self.assertEqual(float(g.find(NS+'circle').get('cy')),89)
        self.assertEqual(float(g.find(NS+'line').get('y1')),97)
        self.assertIn(300,u['bands']['voice0_grace'])
        self.assertNotIn(265,u['clock_points'])
        synchronize([u]);u.update(pickup=False,display_number=1,block={'canonical_first':1,'occurrences':[{'first':1}]},pickup_offset=0,markers=[],extras=[],volta_spans=[],meter=[4,4],show_meter=False)
        root,_,_=make_reference_row([u],{},3000)
        rendered=next(x for x in root.iter(NS+'g') if x.get('data-grace')=='true')
        for glyph in root.iter(NS+'g'):
            if glyph.get('class') == 'vocal-time-glyph' and glyph.get('data-grace') == 'false':
                self.assertEqual(glyph.find(NS+'text').get('text-rendering'), 'geometricPrecision')
        self.assertAlmostEqual(float(rendered.find(NS+'text').get('x')),480*u['time_scale']-35,places=3)
        self.assertAlmostEqual(float(rendered.find(NS+'circle').get('cx')),480*u['time_scale']-35,places=3)

if __name__=='__main__':unittest.main()
