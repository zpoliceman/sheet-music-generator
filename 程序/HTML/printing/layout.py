"""参考常见弹唱谱：行内指型图、上方TAB、下方演唱简谱及歌词。只重排源矢量图。"""
from __future__ import annotations
from collections import defaultdict
from copy import deepcopy
import math
import re
from .notation import (NS,node,text_width,bold_width,original_parts as source_parts,warp,
    vocal_bounds,tab_y as source_tab_y,draw_repeat,row_partition)

from .proportional import barline_offset, bind_clock, mapping, synchronize
from .barlines import draw_barline, replace_vocal_barlines


def original_parts(source):
    units,charts,plan,hashes,markers=source_parts(source)
    for unit in units:bind_clock(unit,plan['actual_measure_timeline'])
    return units,charts,plan,hashes,markers


from .vertical_profile import (diagram, REFERENCE_TO_SVG as PAPER_SCALE, STRING_STEP,
    LYRIC_FONT, NUMERAL_FONT, VOICE_SCALE, FRET_FONT, LABEL_FONT, GRID_WIDTH)

STRING_GAP=STRING_STEP*PAPER_SCALE
STAFF_HEIGHT=5*STRING_GAP
LYRIC_SIZE=round(LYRIC_FONT*VOICE_SCALE*PAPER_SCALE)
NUMERAL_SIZE=round(NUMERAL_FONT*VOICE_SCALE*PAPER_SCALE)
TAB_SIZE=FRET_FONT*PAPER_SCALE
CHART_SCALE=GRID_WIDTH*PAPER_SCALE/55
CHART_NAME_SIZE=8.5*PAPER_SCALE

def tab_y(y):
    if y<=427:return (y-337)*STRING_GAP/18
    if y<=435:return STAFF_HEIGHT+(y-427)*.8
    return STAFF_HEIGHT+6.4+(y-435)*.72


def monochrome(root):
    for e in root.iter():
        for name in ('fill','stroke'):
            value=e.get(name)
            if value and value not in ('none','white','#fff','#ffffff'):
                e.set(name,'#111')
    return root


def chart_extents(chart):
    # 起始品数字位于指板左边；名称与实际指板共用中心。
    name=chart['name']
    return max(53.,bold_width(name,CHART_NAME_SIZE)/2+3),max(40.,bold_width(name,CHART_NAME_SIZE)/2+3)


def actual_chart_extents(chart):
    start=next((e.text for e in chart['node'] if e.get('class')=='position-label'),None)
    fret=''.join(re.findall(r'\d+',start or ''))
    left=max(45.,bold_width(chart['name'],CHART_NAME_SIZE)/2+3)
    if fret and fret!='1':left=max(left,46+text_width(fret,18)+2)
    return left,max(45.,bold_width(chart['name'],CHART_NAME_SIZE)/2+3)

def chart_ink_extents(chart):
    # The regular layout adds generous margins. A compact row needs only ink plus its inter-chart gap.
    center = float(chart['node'].find(NS+'text').get('x'))
    left = right = bold_width(chart['name'], CHART_NAME_SIZE) / 2 + 1
    for mark in chart['node']:
        kind = mark.get('class')
        if kind == 'position-label':
            fret = ''.join(re.findall(r'\d+', mark.text or ''))
            if fret and fret != '1':
                left = max(left, 46 + text_width(fret, 18))
        elif kind == 'string-status' or kind == 'pressed-string':
            x = float(mark.get('x') or mark.get('cx')) - center
            radius = (text_width(mark.text, float(mark.get('font-size'))) / 2
                      if kind == 'string-status' else float(mark.get('r')))
            left = max(left, CHART_SCALE * (radius - x))
            right = max(right, CHART_SCALE * (radius + x))
        elif kind in ('string-line', 'fret-line', 'barre'):
            half_stroke = float(mark.get('stroke-width', 1)) / 2
            ends = [float(mark.get(k)) - center for k in ('x1', 'x2')]
            left = max(left, CHART_SCALE * (half_stroke - min(ends)))
            right = max(right, CHART_SCALE * (max(ends) + half_stroke))
    return left, right


def chart_slot(charts,padding=24):
    bottom=0
    for chart in charts:
        for e in chart['node'].iter():
            if e.tag==NS+'text':continue
            for attr in ('y','y1','y2','cy'):
                if e.get(attr) is not None:
                    y=float(e.get(attr))+(float(e.get('height',0)) if attr=='y' else float(e.get('r',0)) if attr=='cy' else 0)
                    bottom=max(bottom,44+(y-70)*.9*CHART_SCALE)
    return max(38*PAPER_SCALE,math.ceil(bottom+padding))

def tab_top_padding(tab):
    above=0.
    if tab.find(".//*[@data-technique-id][@data-string='1']") is not None:
        above=26.
    for e in tab.iter():
        if e.tag==NS+'text' and float(e.get('y',400))<337:
            y=float(e.get('y'));size=float(e.get('font-size',13));above=max(above,(337-y+size*1.1)*STRING_GAP/18)
        elif e.tag==NS+'circle' and float(e.get('cy',400))<337:
            above=max(above,(337-float(e.get('cy'))+float(e.get('r',0)))*STRING_GAP/18)
    return max(24.,above+5)

def prepare_reference(unit,charts):
    left=unit['left'];centers=unit['centers'];bands=defaultdict(dict)
    def take(x,lo,hi,band,column=None):
        at=column if column is not None else min(centers,key=lambda a:abs(a-x));old=bands[band].get(at,(0.,0.))
        bands[band][at]=(min(old[0],x+lo-at),max(old[1],x+hi-at))
        return at
    def text(text,x,size,anchor,band,column=None):
        if band.endswith('_lyric'):
            from .notation import lyric_extents
            width,left,right=lyric_extents(text,size)
        else:
            width=text_width(text,size);left,right=0.,width
        origin=-{'start':0,'middle':.5,'end':1}.get(anchor,.5)*width
        return take(x,origin+left-1.8,origin+right+1.8,band,column)
    for i,layer in enumerate(unit['voices']):
        off=float(layer.get('x'))-float(layer.get('viewBox').split()[0])-left
        grace_columns={}
        parents={child:parent for parent in layer.iter() for child in parent}
        groups=list(layer.iter(NS+'g'))
        for grace in groups:
            if grace.get('class')!='vocal-time-glyph' or grace.get('data-grace')!='true':continue
            main=next((g for g in groups if g.get('class')=='vocal-time-glyph' and g.get('data-grace')!='true' and g.get('data-start-tick')==grace.get('data-start-tick')),None)
            if main is None or main.find(NS+'text') is None:raise ValueError('装饰音缺少同一时刻的主音，不能猜测它应跟随哪一个音。')
            anchor=float(main.find(NS+'text').get('x'))
            if grace.get('data-print-grace-raised')!='true':
                glyph=grace.find(NS+'text');gx=float(glyph.get('x'));size=float(glyph.get('font-size',19))
                # The source writer draws octave dots and short duration strokes
                # as siblings. Move those exact centred marks with their grace.
                parent=parents[grace]
                for mark in list(parent):
                    circle=mark.tag==NS+'circle' and abs(float(mark.get('cx',-1))-gx)<.01 and 50<=float(mark.get('cy',0))<=155
                    short=mark.tag==NS+'line' and mark.get('y1')==mark.get('y2') and abs((float(mark.get('x1'))+float(mark.get('x2')))/2-gx)<.01 and abs(float(mark.get('x2'))-float(mark.get('x1')))<=size*1.1 and 80<=float(mark.get('y1'))<=155
                    if circle or short:parent.remove(mark);grace.append(mark)
                shifted=warp(grace,lambda x:x,lambda y:y-36)
                shifted.set('data-print-grace-raised','true')
                parent=parents[grace];index=list(parent).index(grace);parent.remove(grace);parent.insert(index,shifted);grace=shifted
            grace.set('data-print-grace-anchor-x',str(anchor))
            # A small white halo keeps a slur behind an ornament from cutting
            # through its numeral. The slur, pitch and duration remain intact.
            for glyph in grace.iter(NS+'text'):
                glyph.set('stroke','white');glyph.set('stroke-width','4')
                glyph.set('stroke-linejoin','round');glyph.set('paint-order','stroke fill')
            for e in grace.iter():grace_columns[e]=round(anchor+off,3)
        for e in layer.iter(NS+'text'):
            y=float(e.get('y',0));size=float(e.get('font-size',20))
            if 160<=y<=185 and e not in grace_columns:e.set('font-size',str(LYRIC_SIZE));size=LYRIC_SIZE
            elif size==28:e.set('font-size',str(NUMERAL_SIZE));size=NUMERAL_SIZE
            if 50 <= y <= 185:
                kind = 'grace' if e in grace_columns else 'lyric' if y >= 160 else 'note'
                column = text(e.text or '', float(e.get('x'))+off, size, e.get('text-anchor','middle'),
                              f'voice{i}_{kind}', grace_columns.get(e))
                if kind == 'note':
                    # Use the same vector metrics for plain and condensed numerals.
                    # Pixel rounding can widen even an unscaled digit into the next beat.
                    e.set('text-rendering', 'geometricPrecision')
                    e.set('data-figure-column', str(column))
                elif kind == 'lyric':
                    e.set('data-lyric-column', str(column))
        for circle in layer.iter(NS+'circle'):
            y=float(circle.get('cy',0))
            if 50<=y<=160:
                x=float(circle.get('cx'))+off;r=float(circle.get('r',0))
                kind = 'grace' if circle in grace_columns else 'note'
                column = take(x,-r-1,r+1,f'voice{i}_{kind}',grace_columns.get(circle))
                if kind == 'note':
                    circle.set('data-figure-column', str(column))
        for line in layer.iter(NS+'line'):
            if (line not in grace_columns and line.get('y1') == line.get('y2')
                    and 130 <= float(line.get('y1')) <= 165):
                for key in ('x1','x2'):
                    x = float(line.get(key)) + off
                    line.set('data-column-'+key, str(min(centers,key=lambda c:abs(c-x))))
        monochrome(layer)
    def reserve_techniques(tab, offset):
        heads={g.get('data-note-id'):float(g.find(NS+'text').get('x'))+offset
               for g in tab.iter(NS+'g') if g.get('data-note-id')}
        labels=set()
        for link in tab.findall(".//*[@data-technique-id]"):
            labels.add(link.find(NS+'text'))
            half=17 if max(int(link.get('data-'+k+'-fret')) for k in ('from','to'))>=10 else 13
            for side in ('from','to'):
                x=heads[link.get('data-'+side+'-note-id')]
                take(x,-half,half,'string_technique_'+link.get('data-technique-id'))
        return labels
    labels=reserve_techniques(unit['tab'],-left)
    for e in unit['tab'].iter(NS+'text'):
        if e in labels:continue
        if e.get('y')=='489':continue
        size=TAB_SIZE if e.get('font-size')=='18' else float(e.get('font-size',18))
        string=round((float(e.get('y',343))-343)/18)
        text(e.text or '',float(e.get('x'))-left,size,e.get('text-anchor','middle'),f'string{string}')
    diagram_ink = defaultdict(dict)
    def reserve_chart(instance, band):
        chart = charts[instance['key']]
        x = instance['old_x']
        lo, hi = actual_chart_extents(chart)
        column = take(x, -lo-3, hi+3, band)
        lo, hi = chart_ink_extents(chart)
        old_lo, old_hi = diagram_ink[band].get(column, (0., 0.))
        diagram_ink[band][column] = min(old_lo, x-column-lo), max(old_hi, x-column+hi)
    for chart in unit['charts']:
        reserve_chart(chart, 'inline_diagram')
    for vi,variant in enumerate(unit.get('variants',[])):
        labels=reserve_techniques(variant['tab'],variant['offset'])
        for e in variant['tab'].iter(NS+'text'):
            if e in labels:continue
            if e.get('y')=='489':continue
            size=TAB_SIZE if e.get('font-size')=='18' else float(e.get('font-size',18))
            string=round((float(e.get('y',343))-343)/18)
            text(e.text or '',float(e.get('x'))+variant['offset'],size,e.get('text-anchor','middle'),f'variant{vi}_string{string}')
        for chart in variant['charts']:
            reserve_chart(chart, f'variant{vi}_diagram')
    unit['diagram_ink'] = dict(diagram_ink)
    # Merge the footprints that a vertical divider has to pass between.
    # Lyrics and chord diagrams are above or below the divider.
    ink = {}
    for band, marks in bands.items():
        if 'string' in band or band.endswith('_note'):
            for x, (lo, hi) in marks.items():
                tick = unit['clock_points'][x]
                old_lo, old_hi = ink.get(tick, (lo, hi))
                ink[tick] = min(old_lo, lo), max(old_hi, hi)
    unit.update(bands=dict(bands), barline_ink=[(t, *extents) for t, extents in ink.items()])



def diagram_anchor(unit,instance,targets):
    # A chord diagram remains centred on its guitar time, including bar starts.
    from .subdivision_spacing import layout_tick
    if unit.get('packed_columns'):
        return unit['packed_ticks'][instance['time_tick']]
    return layout_tick(unit,instance['time_tick'])*unit['time_scale']



def inline_chart(chart,instance,x,y,row_ratio):
    root=node('g',transform=f'translate({x:g},{y:g})',data_inline_chart='true',data_chart_key=instance['key'],data_chord_name=chart['name'],data_start_tick=instance['node'].get('data-start-tick'),data_plan_id=instance['node'].get('data-plan-id'))
    if row_ratio < 1:
        root.set('transform', f'translate({x:g},{y:g}) scale({1 / row_ratio:.10g},1)')
    if instance['node'].get('data-guide-role'):
        root.set('data-guide-role',instance['node'].get('data-guide-role'))
    import xml.etree.ElementTree as ET
    grip=chart.get('grip')
    if grip is None:
        # Archived guides only contain the engraved template. Recover the same
        # six strings and fret positions before using the shared paper drawing.
        original=instance['node']
        xs=sorted(float(e.get('x1')) for e in original if e.get('class')=='string-line')
        ys=sorted(float(e.get('y1')) for e in original if e.get('class')=='fret-line')
        pos=next((int(re.search(r'\d+',e.text)[0]) for e in original if e.get('class')=='position-label'),1)
        string=lambda x:6-min(range(6),key=lambda i:abs(xs[i]-float(x)))
        fret=lambda y:pos+int((float(y)-ys[0])/(ys[1]-ys[0]))
        frets={};barre=None
        for e in original:
            cls=e.get('class')
            if cls=='pressed-string':frets[string(e.get('cx'))]=fret(e.get('cy'))
            elif cls=='string-status' and e.text=='○':frets[string(e.get('x'))]=0
            elif cls=='barre':barre=(string(e.get('x1')),string(e.get('x2')),fret(e.get('y1')))
        grip={'frets':frets,'barre':barre}
    drawing=diagram({**grip,'name':chart['name']},0,0,0,0,'')
    ink=ET.fromstring(f'<svg xmlns="http://www.w3.org/2000/svg">{drawing}</svg>')[0]
    wrapper=node('g',transform=f'scale({PAPER_SCALE:.9f})',font_family='Microsoft YaHei, sans-serif',fill='#192321')
    wrapper.append(ink);root.append(wrapper)
    return root


def styled_tab(original,xmap,top,start,end,draw_start):
    tab=deepcopy(original);tab.attrib.pop('transform',None)
    strings = [e for e in tab if e.get('class') == 'tab-string-line']
    source_edges = {float(strings[0].get(key)) for key in ('x1', 'x2')}
    first_string, last_string = min(float(e.get('y1')) for e in strings), max(float(e.get('y1')) for e in strings)
    for e in list(tab):
        if (e.tag == NS+'line' and e.get('x1') == e.get('x2')
                and e.get('data-rhythm-tick') is None and float(e.get('x1')) in source_edges
                and float(e.get('y1')) <= first_string and float(e.get('y2')) >= last_string):
            tab.remove(e)
            continue
        if e.tag==NS+'text' and e.get('y')=='489':tab.remove(e)
    # 传统弹唱六线谱的节奏竖线从本次拨弦的最低音头接出。
    for stem in tab.iter(NS+'line'):
        if stem.get('data-rhythm-tick') is None:continue
        x=float(stem.get('x1'));heads=[]
        for note in tab.iter(NS+'g'):
            if not note.get('data-note-id') or note.get('data-continuation')=='true':continue
            t=note.find(NS+'text')
            if t is not None and abs(float(t.get('x'))-x)<.01:heads.append(float(t.get('y'))-6)
        if not heads:
            for arrow in tab.iter(NS+'line'):
                if arrow.get('class')=='strum-shaft' and abs(float(arrow.get('x1'))-x)<.01:
                    heads.append(max(float(arrow.get('y1')),float(arrow.get('y2'))))
        if heads:stem.set('y1',str(max(heads)+7.5))
    tab=warp(tab,xmap,tab_y,tab=True)
    for note in tab.iter(NS+'g'):
        if not note.get('data-note-id'):continue
        t=note.find(NS+'text')
        if t is None:continue
        t.set('y',str(float(t.get('y'))-6*STRING_GAP/18));t.set('dominant-baseline','central');t.set('font-size',str(TAB_SIZE))
    for line in tab.iter(NS+'line'):
        if line.get('class')=='tab-string-line':
            line.set('stroke-width','1.35')
            line.set('x1', f'{start:g}')
            line.set('x2', f'{end:g}')
    if draw_start:
        draw_barline(tab, start, 0, STAFF_HEIGHT, 'tab')
    draw_barline(tab, end, 0, STAFF_HEIGHT, 'tab')
    for e in tab.iter(NS+'text'):
        if e.get('font-size')=='24':e.set('font-size',str(TAB_SIZE))
        if e.text=='x':e.set('font-family','Arial');e.text='×';e.set('font-size',str(TAB_SIZE))
    for e in tab.iter(NS+'rect'):
        if e.get('fill')=='white':
            # 临时品数留白略宽于字形；不遮相邻拍的符号。
            w=float(e.get('width'));e.set('x',str(float(e.get('x'))-1));e.set('width',str(w+2))
    tab.set('transform',f'translate(0,{top:g})');return monochrome(tab)


def narrow_figures(layer, widths, targets):
    """Keep each time column stationary, including its dots and duration marks."""
    if not widths:
        return
    for e in layer.iter():
        column = e.get('data-figure-column')
        if column is not None and float(column) in widths:
            col = float(column)
            centre, factor = targets[col], widths[col]
            # Scale the glyph about its own time column, not the page origin.
            transform = f'translate({centre:.8f},0) scale({factor:.8f},1) translate({-centre:.8f},0)'
            e.set('transform', (transform+' '+e.get('transform','')).strip())
            if e.tag == NS+'text':
                e.set('text-rendering','geometricPrecision')
        if e.tag == NS+'line':
            for key in ('x1','x2'):
                column = e.get('data-column-'+key)
                if column is not None and float(column) in widths:
                    col = float(column)
                    x = targets[col] + (float(e.get(key)) - targets[col]) * widths[col]
                    e.set(key, f'{x:.8f}')


def place_words(layer, layout, targets, occupied):
    for label in layer.iter(NS+'text'):
        col = label.get('data-lyric-column')
        if col is None or float(col) not in layout:
            continue
        col = float(col)
        width, shift = layout[col]
        label.set('font-size',f"{float(label.get('font-size'))*width:.8f}")
        label.set('transform', f'translate({shift:.8f},0)')
        label.set('text-rendering', 'geometricPrecision')
    # Keep the visible portions of lyric extenders clear of the adjusted words,
    # including a neighbouring measure's first or last word.
    for parent in list(layer.iter()):
        for line in list(parent):
            if line.tag != NS+'line' or line.get('y1') != line.get('y2') or float(line.get('y1',0)) != 177:
                continue
            x, end = float(line.get('x1')), float(line.get('x2'))
            blocked = [(lo, hi) for lo, hi in occupied if x < hi and lo < end]
            if not blocked:
                continue
            index = list(parent).index(line)
            parent.remove(line)
            for lo, hi in [*blocked, (end, end)]:
                if lo > x:
                    segment = deepcopy(line)
                    segment.set('x1', str(x))
                    segment.set('x2', str(min(end,lo)))
                    parent.insert(index, segment)
                    index += 1
                x = max(x, hi)


def make_reference_row(row_units,charts,native_width):
    # TAB字母占一小列，时间列和小节边界随后共同排布。
    prefix=36.;left_gutter=row_units[0]['row_left_gutter'];right_gutter=row_units[0]['row_right_gutter']
    widths=[u['width'] for u in row_units]
    if prefix+left_gutter+sum(widths)+right_gutter>native_width+.02:
        raise ValueError('本行按共同时间比例放不下，需要换行，不能局部挤压音符。')
    layers=[v for u in row_units for v in u['voices']]
    vmin,vmax=vocal_bounds(layers);vheight=vmax-vmin
    passes=max(len(u['voices']) for u in row_units)
    has_charts=any(u['charts'] for u in row_units)
    top_mark=52 if any(m['kind'] in ('segno','coda','volta_1','volta_2') for u in row_units for m in [*u['markers'],*u.get('volta_spans',[])]) else 0
    other_cues=[e for u in row_units for e in u['extras'] if e.get('data-pass-label') is None and e.get('data-unpitched-lyric') is None and e.get('data-pitch-motion') is None]
    chart_top=4+top_mark+(30 if other_cues else 0)
    slot=chart_slot([charts[c['key']] for u in row_units for c in u['charts']],max(tab_top_padding(u['tab']) for u in row_units))
    tab_top=chart_top+(slot if has_charts else 19)
    voice_top=tab_top+STAFF_HEIGHT+44
    extra_tail=31 if any(e.get('data-unpitched-lyric') is not None or e.get('data-pitch-motion') is not None for u in row_units for e in u['extras']) else 0
    route_tail=29 if any(m['kind'] in ('ds','to_coda','fine') for u in row_units for m in u['markers']) else 0
    vertical = row_units[0].get('vertical_positions')
    shifts = vertical['shifts'] if vertical else [0.] * passes
    voice_bottom = vertical['bottom'] if vertical else voice_top+passes*(vheight+6)
    variant_passes=sorted({v['pass'] for u in row_units for v in u.get('variants',[])})
    variant_band={value:index for index,value in enumerate(variant_passes)}
    variant_slot=max([300.]+[chart_slot([charts[c['key']] for c in v['charts']],tab_top_padding(v['tab']))+186 for u in row_units for v in u.get('variants',[])])
    height=voice_bottom+extra_tail+route_tail+5+len(variant_passes)*variant_slot
    root=node('svg',viewBox=f'0 0 {native_width:g} {height:g}',width=native_width,height=height,data_layout='inline-tab-vocal',data_time_axis='shared-beats' if any('spacing_by_tick' in u for u in row_units) else 'guitar-uniform',data_pixels_per_tick=row_units[0]['time_scale'])
    ratio = row_units[0].get('horizontal_ratio', 1.)
    if ratio < 1:
        root.set('preserveAspectRatio', 'none')
        root.set('data-horizontal-ratio', str(ratio))
    word_bounds = defaultdict(list)
    row_x = 0.
    for u in row_units:
        for band, adjusted in u.get('word_layout', {}).items():
            for col in adjusted:
                centre = row_x + u['positions'][col]
                lo, hi = u['bands'][band][col]
                word_bounds[band].append((centre+lo,centre+hi))
        row_x += u['width']
    for bounds in word_bounds.values():
        bounds.sort()
    # All layers meet at the same column. The beat itself stays on its time axis.
    # The outer margins leave enough room for a thicker line even when the
    # browser rounds a full-width digit outward by a fraction of a pixel.
    printed_scale=row_units[0].get('printed_x_scale')
    offsets = [12/printed_scale-prefix-left_gutter if printed_scale else -left_gutter+4]
    for previous, following in zip(row_units, row_units[1:]):
        offsets.append(following['packed_edge'] if following.get('packed_columns') else barline_offset(previous, following, previous['time_scale']))
    offsets.append(right_gutter-(2/printed_scale if printed_scale else 4))
    variant_staff_offsets = {
        occurrence:
        max(chart_slot([charts[c['key']] for c in v['charts']], tab_top_padding(v['tab']))
            for u in row_units for v in u.get('variants', []) if v['pass']==occurrence)
        for occurrence in variant_passes
    }
    left=prefix+left_gutter;semantic=[]
    for index,(unit,width) in enumerate(zip(row_units,widths)):
        mx,targets=mapping(unit,width)
        start, end = offsets[index], width + offsets[index+1]
        previous = row_units[index-1] if index else None
        group=node('g',transform=f'translate({left:g},0)',data_print_measure=unit['number'],data_bar_width=width,data_time_start_tick=unit['time_start'],data_time_end_tick=unit['time_end'])
        label='引子' if unit.get('unmetered_intro') else '弱起' if unit['pickup'] else str(unit['display_number'])
        if len(unit['voices'])>1:
            label+=' / '+','.join(str(o['first']+unit['number']-unit['block']['canonical_first']-unit['pickup_offset']) for o in unit['block']['occurrences'][1:])
        meter_caption = '/'.join(map(str,unit['meter'])) if unit['show_meter'] else ''
        number=node('text',label+('　'+meter_caption if meter_caption else ''),x=start+3,y=tab_top-PAPER_SCALE,
                    font_size=LABEL_FONT*PAPER_SCALE,fill='#59655f',data_measure_label='true')
        if meter_caption:
            number.set('data-meter-change','true');number.set('data-meter',meter_caption)
        group.append(number)
        for chart in unit['charts']:
            chart_y=chart_top
            group.append(inline_chart(charts[chart['key']],chart,diagram_anchor(unit,chart,targets),chart_y,ratio))
        if unit.get('opening_no_chord'):
            group.append(node('text','N.C.',x=(start+end)/2,y=chart_top+14,font_size=15,
                              text_anchor='middle',fill='#192321',data_opening_no_chord='true'))
        group.append(styled_tab(unit['tab'],lambda x:mx(x-unit['left']),tab_top,start,end,index==0))
        for p,layer in enumerate(unit['voices']):
            off=float(layer.get('x'))-float(layer.get('viewBox').split()[0])-unit['left']
            copied=warp(layer,lambda x:mx(x+off))
            for original_g,copied_g in zip(layer.iter(NS+'g'),copied.iter(NS+'g')):
                if original_g.get('data-grace')!='true':continue
                anchor=float(original_g.get('data-print-grace-anchor-x'))
                target=targets[round(anchor+off,3)]
                moved=warp(original_g,lambda x:target+x-anchor)
                copied_g.clear();copied_g.attrib.update(moved.attrib);copied_g.extend(list(moved))
            narrow_figures(copied, unit.get('figure_widths', {}).get(f'voice{p}_note', {}), targets)
            band = f'voice{p}_lyric'
            if band in word_bounds:
                row_x = left-prefix-left_gutter
                place_words(copied, unit.get('word_layout', {}).get(band, {}), targets,
                            [(lo-row_x,hi-row_x) for lo,hi in word_bounds[band]])
            copied.set('x','0');copied.set('y',f'{voice_top+p*(vheight+6)+shifts[p]:g}')
            copied.set('viewBox',f'0 {vmin:g} {width:g} {vheight:g}')
            copied.set('width',f'{width:g}');copied.set('height',f'{vheight:g}')
            copied.set('style',f'width:{width:g}px;height:{vheight:g}px;overflow:visible')
            draw_start = previous is None or p >= len(previous['voices'])
            replace_vocal_barlines(copied, (start, end) if draw_start else (end,))
            group.append(copied)
            if len(unit['voices'])>1 and (index==0 or len(row_units[index-1]['voices'])!=len(unit['voices'])):
                # A raised grace note can occupy the usual pass-number position
                # directly above the first digit. Use the inset at the row edge.
                x=-16 if index==0 else 0
                if index==0 and any(g.get('data-grace')=='true' and
                                    float(g.find(NS+'text').get('x')) < 20 for g in copied.iter(NS+'g')):
                    x=start+4
                group.append(node('text',f'{p+1}.',x=x,y=voice_top+p*(vheight+6)+20+shifts[p],
                                  font_size=16,fill='#111',data_pass_label=p+1))
        for e in unit['extras']:
            if e.get('data-unpitched-lyric') is not None or e.get('data-pitch-motion') is not None:
                copied=deepcopy(e);copied.set('x',f'{mx(float(e.get("x"))-unit["left"]):g}');copied.set('y',f'{voice_bottom+22:g}');copied.set('font-size','21');group.append(monochrome(copied))
        for e in unit['extras']:
            if e.get('data-pass-label') is None and e.get('data-unpitched-lyric') is None and e.get('data-pitch-motion') is None:
                copied=deepcopy(e);copied.set('x',f'{mx(float(e.get("x"))-unit["left"]):g}');copied.set('y',f'{chart_top-5:g}');copied.set('font-size','20');group.append(monochrome(copied))
        for variant in unit.get('variants',[]):
            occurrence = variant['pass']
            top=voice_bottom+extra_tail+route_tail+12+variant_band[occurrence]*variant_slot
            group.append(node('text',f"第{variant['pass']}遍用下方奏法（第{variant['source_measure']-unit['pickup_offset']}小节）",x=width/2,y=top+18,font_size=17,text_anchor='middle',fill='#111',data_variant_caption=variant['source_measure']))
            alt_group=node('g',data_variant_source_measure=variant['source_measure'],data_variant_canonical_measure=unit['number'],data_variant_pass=variant['pass'])
            for chart in variant['charts']:alt_group.append(inline_chart(charts[chart['key']],chart,diagram_anchor(unit,chart,targets),top+25,ratio))
            draw_start = previous is None or all(v['pass'] != occurrence for v in previous.get('variants', []))
            alt_group.append(styled_tab(variant['tab'],lambda x:mx(x+variant['offset']),top+25+variant_staff_offsets[occurrence],start,end,draw_start))
            group.append(alt_group)
        for mark in unit['markers']:
            kind=mark['kind']
            marker=node('g',data_print_marker=kind,data_at_measure=unit['number'],data_first=mark['first'],data_last=mark['last'],data_target=mark.get('target') or '')
            group.append(marker)
            if kind in ('segno','coda'):
                draw_repeat(marker,kind,4,18,mark['text']);marker.append(node('text',mark['text'],x=32,y=34,font_size=21,fill='#111'))
            elif kind in ('ds','to_coda','fine'):
                draw_repeat(marker,kind,width-2,voice_bottom+extra_tail+2,mark['text'],True)
            elif kind in ('repeat_start','repeat_end'):
                x=start if kind=='repeat_start' else end
                inside=x+(6 if kind=='repeat_start' else -6)
                marker.append(node('line',x1=inside,y1=tab_top,x2=inside,y2=tab_top+STAFF_HEIGHT,stroke='#111',stroke_width=1.6))
                for yy in (1.6*STRING_GAP,2.65*STRING_GAP):marker.append(node('circle',cx=x+(12 if kind=='repeat_start' else -12),cy=tab_top+yy,r=2,fill='#111'))
        root.append(group);left+=width
        semantic.append({'number':unit['number'],'allocated_width':width,'source_width':unit['width'],'anchor_positions':[[x,targets[x]] for x in unit['centers']],'diagram_count':len(unit['charts']),'time_duration':unit['time_duration'],'pixels_per_tick':unit['time_scale'],'figure_widths':unit.get('figure_widths',{}),'time_anchors':[[x,unit.get('source_clock_points',unit['clock_points'])[x],targets[x]] for x in unit['centers']]})
    for y in (i*STRING_GAP for i in range(6)):root.append(node('line',x1=0,y1=tab_top+y,x2=prefix+left_gutter+offsets[0],y2=tab_top+y,stroke='#111',stroke_width=1.05))
    for char,y in zip('TAB',(1.2*STRING_GAP,2.7*STRING_GAP,4.2*STRING_GAP)):root.append(node('text',char,x=17,y=tab_top+y,font_size=21,font_family='Georgia',text_anchor='middle',fill='#111'))
    # 一二房子横跨实际结束段，跨谱行时延续；普通反复保留原位置。
    spans={(m['kind'],m['first'],m['last']) for u in row_units for m in u.get('volta_spans',[])}
    for kind,first,last in sorted(spans):
        selected=[i for i,u in enumerate(row_units) if first<=u['number']<=last]
        if not selected:continue
        start=prefix+left_gutter+sum(widths[:selected[0]])+offsets[selected[0]]+3
        end=prefix+left_gutter+sum(widths[:selected[-1]+1])+offsets[selected[-1]+1]-3
        bracket=node('g',data_volta_kind=kind,data_first=first,data_last=last)
        bracket.append(node('line',x1=start,y1=14,x2=end,y2=14,stroke='#111',stroke_width=1.5))
        if row_units[selected[0]]['number']==first:bracket.append(node('line',x1=start,y1=14,x2=start,y2=28,stroke='#111',stroke_width=1.5))
        if row_units[selected[-1]]['number']==last:bracket.append(node('line',x1=end,y1=14,x2=end,y2=28,stroke='#111',stroke_width=1.5))
        bracket.append(node('text',kind.rsplit('_',1)[-1]+'.',x=start+6,y=34,font_size=21,fill='#111'))
        root.append(bracket)
    root.append(node('line',x1=0,y1=tab_top,x2=0,y2=voice_bottom-6,stroke='#111',stroke_width=1.15))
    return root,height,semantic

def reference_partition(units,row_count):
    # 参考谱中密集行采用三小节；其余优先四至五小节。
    dp={(0,0):(0.,0.,[])}
    for count in range(1,row_count+1):
        for end in range(1,len(units)+1):
            best=None
            for length in ((1,2,3,4,5) if len(units)<6 or row_count>math.ceil(len(units)/3) else (3,4,5)):
                begin=end-length;previous=dp.get((count-1,begin))
                if previous is None:continue
                width=sum(u['width'] for u in units[begin:end])+units[begin]['row_left_gutter']+units[begin]['row_right_gutter']
                crossings=sum(units[k]['block'].get('repeat_group')!=units[k-1]['block'].get('repeat_group') for k in range(begin+1,end))
                candidate=(max(previous[0],width),previous[1]+width*width+crossings*10000+(5000 if length==3 else 0),previous[2]+[(begin,end)])
                if best is None or candidate[:2]<best[:2]:best=candidate
            if best:dp[count,end]=best
    return dp.get((row_count,len(units)))
