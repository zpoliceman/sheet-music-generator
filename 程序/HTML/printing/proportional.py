"""Uniform musical time positions for the guitar/vocal print layout.

Only SVG positions are changed. Tick values, notes, rests, words and actions are
read from the source and retained. Every row shares one horizontal scale; continued parts retain the same scale.
"""
from bisect import bisect_left
from collections import defaultdict
from .vocal_spacing import FIGURE_GAP, compact_figures, fit_words

NS='{http://www.w3.org/2000/svg}'


def bind_clock(unit, timeline):
    timing=timeline[unit['number']-1]
    start,end=timing['start_tick'],timing['end_tick']
    points={};evidence=[]

    def add(x,tick,kind):
        x=round(float(x),3);tick=float(tick)
        if not -.01<=tick<=end-start+.01:
            raise ValueError(f"第{unit['number']}小节的{kind}时间超出小节，不能猜测横向位置。")
        tick=min(end-start,max(0.,tick))
        if x in points and abs(points[x]-tick)>.01:
            raise ValueError(f"第{unit['number']}小节同一源坐标对应不同时间，不能按字宽替代时间。")
        points[x]=tick;evidence.append({'old_x':x,'tick':tick,'kind':kind})

    def guitar(tab,offset,origin):
        for e in tab.iter():
            if e.get('data-rhythm-tick') is not None:
                add(float(e.get('x1'))+offset,float(e.get('data-rhythm-tick'))-origin,'guitar_rhythm')
            if e.get('data-note-id') and e.tag==NS+'g':
                text=e.find(NS+'text')
                if text is not None:
                    # A held note crossing a bar begins visually at this bar's edge.
                    add(float(text.get('x'))+offset,max(0.,float(e.get('data-start-tick'))-origin),'guitar_note')

    guitar(unit['tab'],-unit['left'],start)
    for layer in unit['voices']:
        offset=float(layer.get('x'))-float(layer.get('viewBox').split()[0])-unit['left']
        for e in layer.iter(NS+'g'):
            if e.get('class')!='vocal-time-glyph' or e.get('data-grace')=='true':continue
            text=e.find(NS+'text')
            if text is not None:add(float(text.get('x'))+offset,e.get('data-start-tick'),'vocal_or_rest')
    for variant in unit.get('variants',[]):
        origin=timeline[variant['source_measure']-1]['start_tick']
        guitar(variant['tab'],variant['offset'],origin)
        for chart in variant['charts']:
            chart['time_tick']=float(chart['node'].get('data-start-tick'))-origin
    for chart in unit['charts']:
        chart['time_tick']=float(chart['node'].get('data-start-tick'))-start
    if not points:raise ValueError(f"第{unit['number']}小节没有带时间的吉他或人声音符。")
    ordered=sorted(points)
    if any(points[b]<points[a]-.01 for a,b in zip(ordered,ordered[1:])):
        raise ValueError(f"第{unit['number']}小节源时间顺序与横坐标相反。")
    strings=[e for e in unit['tab'] if e.get('class')=='tab-string-line']
    unit.update(time_start=start,time_end=end,time_duration=end-start,clock_points=points,
                clock_evidence=evidence,centers=ordered,
                source_edges=(float(strings[0].get('x1'))-unit['left'],float(strings[0].get('x2'))-unit['left']))


def scale_requirement(entries, padding=3.):
    """Minimum pixels per tick; every band is measured without local stretching."""
    result={'pixels_per_tick':64./480,'band':'minimum_readable_spacing'}
    for band,values in entries.items():
        values=sorted(values,key=lambda v:v[0])
        # Merge symbols sharing a time into one visible footprint.
        merged=[]
        for tick,lo,hi in values:
            if merged and abs(tick-merged[-1][0])<.01:
                t,a,b=merged[-1];merged[-1]=(t,min(a,lo),max(b,hi))
            else:merged.append((tick,lo,hi))
        for a,b in zip(merged,merged[1:]):
            gap = FIGURE_GAP if band.endswith('_note_tight') else padding
            needed=(a[2]-b[1]+gap)/(b[0]-a[0])
            if needed>result['pixels_per_tick']:
                result={'pixels_per_tick':needed,'band':band,'first_tick':a[0],'next_tick':b[0],'gap_ticks':b[0]-a[0],'first_right_extent':a[2],'next_left_extent':b[1]}
    return result


def required_scale(entries,padding=3.):
    return scale_requirement(entries,padding)['pixels_per_tick']


def boundary_padding(previous, following):
    # The extra stroke and dots of a repeat sign face into the repeated bar.
    end_repeat = any(m['kind'] == 'repeat_end' for m in previous.get('markers', ()))
    start_repeat = any(m['kind'] == 'repeat_start' for m in following.get('markers', ()))
    # The measured ink boxes already include a margin around each glyph.
    left = 2.25 if 'figure_widths' in previous else 2.5
    right = 2.25 if 'figure_widths' in following else 2.5
    return (17. if end_repeat else left), (17. if start_repeat else right)


def barline_offset(previous, following, scale):
    """Choose one clear column for both staves, before the new downbeat."""
    left_pad, right_pad = boundary_padding(previous, following)
    duration = previous['time_duration']
    left = max(((t - duration) * scale + hi for t, _, hi in previous['barline_ink']), default=-duration * scale)
    right = min((t * scale + lo for t, lo, _ in following['barline_ink']), default=0.)
    if left + left_pad > right - right_pad + .02:
        raise ValueError('相邻小节之间没有足够空隙画小节线。')
    return min(right - right_pad, max(-22., left + left_pad))


def row_geometry(units, reserve_internal_edges=False):
    """Measure symbols at their actual times, including overhang at either edge."""
    entries = defaultdict(list)
    duration = 0.
    left = right = 18.
    for unit in units:
        clock = unit['clock_points']
        for band, items in unit['bands'].items():
            for x, (lo, hi) in items.items():
                entries[band].append((duration + clock[x], lo, hi))
                # The document-wide fallback chooses its line breaks later.
                if reserve_internal_edges:
                    left = max(left, 6 - lo)
                    right = max(right, 6 + hi)
        duration += unit['time_duration']

    limit = scale_requirement(entries)
    for previous, following in zip(units, units[1:]):
        # Different strings and different staves share a single barline.
        # Their marks may be close even when no individual band collides.
        gap = sum(boundary_padding(previous, following))
        for t, _, hi in previous.get('barline_ink', ()):
            for u, lo, _ in following.get('barline_ink', ()):
                dt = previous['time_duration'] - t + u
                needed = (hi - lo + gap) / dt if dt > 0 else float('inf')
                if needed > limit['pixels_per_tick'] and (dt > 0 or not reserve_internal_edges):
                    limit = {'pixels_per_tick': needed, 'band': 'shared_barline',
                             'previous_measure': previous['number'], 'following_measure': following['number']}
    scale = limit['pixels_per_tick']
    for band in entries.values():
        for tick, lo, hi in band:
            left = max(left, 6 - tick * scale - lo)
            right = max(right, 6 + (tick - duration) * scale + hi)
    if units:
        for unit, side in ((units[0], 'left'), (units[-1], 'right')):
            for tick, lo, hi in unit.get('barline_ink', ()):
                if side == 'left':
                    left = max(left, 6 + boundary_padding({}, unit)[1] - tick * scale - lo)
                else:
                    right = max(right, 6 + boundary_padding(unit, {})[0] + (tick - unit['time_duration']) * scale + hi)
    return duration, left, right, limit


def synchronize(units, native_width=None, *, reserve_internal_edges=False):
    duration, left, right, reason = row_geometry(units, reserve_internal_edges)
    scale = reason['pixels_per_tick']
    if native_width is not None:
        scale = max(scale, (native_width - 36 - left - right) / duration)
    offset = 0.
    for unit in units:
        unit['printed_time_offset'] = offset
        offset += unit['time_duration']
    for key in ['first_tick','next_tick']:
        if key not in reason:continue
        owner=next((u for u in units if u['printed_time_offset']<=reason[key]<u['printed_time_offset']+u['time_duration']),units[-1])
        reason[key+'_measure']=owner['number'];reason[key+'_printed_measure']=owner.get('display_number',owner['number'])
    for unit in units:
        unit.update(time_scale=scale,width=unit['time_duration']*scale,
                    row_left_gutter=left,row_right_gutter=right,document_spacing_limit=reason)
        unit['positions']={x:tick*scale for x,tick in unit['clock_points'].items()}
    return scale


def mapping(unit,width):
    expected=unit['time_duration']*unit['time_scale']
    if abs(width-expected)>.01:raise ValueError('小节宽度不能单独拉伸：会改变统一的时间比例。')
    targets=unit['positions'] if unit.get('packed_columns') else {x:tick*unit['time_scale'] for x,tick in unit['clock_points'].items()}
    a,b=unit['source_edges'];keys=sorted(targets)
    def move(x):
        if abs(x-a)<.0001:return 0.
        if abs(x-b)<.0001:return width
        at=bisect_left(keys,x);near=keys[max(0,at-1):min(len(keys),at+1)]
        anchor=min(near,key=lambda p:abs(p-x))
        # Preserve note glyph widths, accidental offsets and grace clusters.
        return targets[anchor]+x-anchor
    return move,targets


def row_fit(candidate, page_width):
    duration, left, right, limit = row_geometry(candidate)
    required = 36 + left + duration * limit['pixels_per_tick'] + right
    return min(.50, page_width / required), required


def fit_compact_row(candidate, page_width, minimum_font, reserve_chart_width=True):
    # Use a fresh copy for every trial, then validate all glyph bands and
    # bar lines with the exact same geometry used for drawing.
    # Use condensed rows only for three whole measures that would otherwise
    # need a line break. Keep the height of the type and the beat grid intact.
    ratios = (1., .90, .80, .72) if len(candidate) == 3 else ((1., .90, .85, .80) if len(candidate)==1 else (1.,))
    for ratio in ratios:
        # The chart is drawn at full width around its beat, even on a condensed row.
        trial_units = candidate
        if ratio < 1 and reserve_chart_width:
            trial_units = []
            for unit in candidate:
                bands = unit['bands'].copy()
                for band, marks in unit['bands'].items():
                    if band.endswith('_diagram'):
                        marks = unit.get('diagram_ink', {}).get(band, marks)
                        bands[band] = {x: (lo / ratio, hi / ratio) for x, (lo, hi) in marks.items()}
                trial_units.append({**unit, 'bands': bands})
        duration, left, right, _ = row_geometry(trial_units)
        trials = []
        for font in (.50, minimum_font):
            scale = (page_width / (font*ratio) - 36 - left - right) / duration - 1e-7
            if scale <= 0:
                continue
            figures = compact_figures(trial_units, scale, boundary_padding)
            fit, required = row_fit(figures, page_width)
            revised = figures
            if fit < minimum_font*ratio:
                revised = fit_words(figures, scale)
                if revised is None:
                    continue
                fit, required = row_fit(revised, page_width)
            if fit < minimum_font*ratio-1e-9:
                continue
            height_scale = max(minimum_font, fit)
            for unit in revised:
                unit['horizontal_ratio'] = min(1., fit/height_scale)
            cost = figure_cost(revised) + len(revised) * (1-height_scale/.50)**2
            trials.append((cost, revised, height_scale, required))
        if trials:
            _, revised, font, required = min(trials, key=lambda t: t[0])
            return revised, font, required
    return None


def figure_cost(units):
    ink = sum((1-w)**2 for u in units for staff in u.get('figure_widths', {}).values() for w in staff.values())
    words = [(w, dx) for u in units for staff in u.get('word_layout', {}).values() for w, dx in staff.values()]
    ratio = units[0].get('horizontal_ratio', 1.)
    return ink + (8 if words else 0) + sum((1-w)**2+(dx/26)**2 for w,dx in words) + 500*(1-ratio)


def row_chart_scales(units, choices, minimum):
    scales = [minimum] * len(units)
    start = 0
    while start < len(units):
        choice = choices.get(start)
        if choice is None:
            start += 1
            continue
        end, scale, _ = choice
        for i in range(start, end):
            if units[i].get('charts') or any(v.get('charts') for v in units[i].get('variants', ())):
                scales[i] = scale
        start = end
    return scales


def plan_rows(units,charts,page_width,make_row,lyric_size,context=None):
    from measure_row_policy import MINIMUM_NOTE_MM, plan_measure_rows
    from .measured_columns import measured_row
    font = .50
    # measured_row already reserves 4.5 SVG units between marks in a band.
    half = ((MINIMUM_NOTE_MM + .04) * 96 / 25.4 / font - 4.5) / 2
    prepared = []
    for unit in units:
        bands = unit['bands'].copy()
        attacks = {e['old_x'] for e in unit['clock_evidence'] if e['kind'] == 'guitar_note'}
        bands['attack_spacing'] = {x: (-half, half) for x in attacks}
        for name, marks in unit['bands'].items():
            if name.endswith('_note'):
                bands[name+'_spacing'] = {x: (-half,half) for x in marks}
        prepared.append({**unit, 'bands': bands})

    from .lyric_fit import NORMAL_PT, fit_lyric_rows
    from .dense_lyric_columns import dense_row
    def fit(start, stop, points):
        factor=points/NORMAL_PT
        group=prepared[start:stop]
        return measured_row(group,page_width,font,factor) or dense_row(group,page_width,font,factor)

    rows, spans, selected = [], [], []
    def unused_voice_lanes(start,stop):
        layers = [len(unit['voices']) for unit in units[start:stop]]
        return len(layers)*max(layers)-sum(layers)

    saved=(context or {}).get('system_breaks',[])
    same=[n for group in saved for n in group]==[u['number'] for u in units]
    path=fit_lyric_rows(len(units),fit,preferred=list(map(len,saved)) if same else (),row_cost=unused_voice_lanes,normal_fit=lambda a,b:measured_row(prepared[a:b],page_width,font,1.))
    for start, stop, group in path:
        rows.append(make_row(group, charts, page_width/font))
        spans.append((start, stop))
        selected.extend(group)
    units[:] = selected
    return rows, spans, [font] * len(rows)
