"""Stroke and independently read the two visible fret numbers, connecting stroke and label."""
from collections import Counter, defaultdict
from itertools import pairwise
from math import ceil, hypot, isfinite
import re
from xml.etree import ElementTree as ET

from guitar_performance_actions import effective_techniques, relative_rows

NS = '{http://www.w3.org/2000/svg}'
ET.register_namespace('', NS[1:-1])
LETTERS = {'hammer_on': 'H', 'pull_off': 'P', 'slide': 'S'}
FIELDS = {'id': 'technique-id', 'kind': 'technique-kind', 'from_note_id': 'from-note-id',
          'to_note_id': 'to-note-id', 'string': 'string', 'from_fret': 'from-fret', 'to_fret': 'to-fret'}
CAP_HEIGHT = .75
LANE_STEP = 7.2
MAX_LANE = 10
PLACEMENTS = (('above', 'outside', 0, False), ('below', 'outside', 0, False),
              ('above', 'inside', 0, False), ('above', 'inside', 0, True),
              *((side, anchor, lane, compact) for lane in range(1, MAX_LANE+1)
                for side, anchor in (('above','outside'), ('below','outside'), ('above','inside'))
                for compact in (False, True)))


def _letter_ascent(size):
    return ceil(CAP_HEIGHT*size)


def _inside_baseline(size):
    return _letter_ascent(size)-(CAP_HEIGHT-.32)*size


def _position(group, left, right, y, scale, choice):
    # Keep the stroke inside the two fret numbers, including two-digit frets.
    wide = any(int(group.get('data-'+k+'-fret')) >= 10 for k in ('from','to'))
    if wide:
        inset = min((right-left)*(.39 if scale < 1. else .37), scale*13)
    else:
        inset = min((right-left)*.32, scale*(8.4 if scale < 1. else 6.6))
    a, b, mid = left+inset, right-inset, (left+right)/2
    placement, label_position, lane, compact = choice
    below, inside = placement == 'below', label_position == 'inside'
    for attr, value, default in (('data-technique-placement', placement, 'above'),
                                 ('data-technique-label', label_position, 'outside'),
                                 ('data-technique-lane', lane, 0)):
        if value == default:
            group.attrib.pop(attr, None)
        else:
            group.set(attr, str(value))
    anchor = y
    y += (1 if below else -1) * lane * LANE_STEP * scale
    size = float(group[1].get('font-size'))
    if group.get('data-technique-kind') == 'slide':
        dy = (3.2 if compact else 4.3) * scale * (1 if int(group.get('data-to-fret')) > int(group.get('data-from-fret')) else -1)
        centre = y - 10*scale if inside else y
        path = f'M {a:.4f} {centre+dy:.4f} L {b:.4f} {centre-dy:.4f}'
        label = y+6.7*scale+_letter_ascent(size) if below else y-6.7*scale
    else:
        side = scale if below else -scale
        rise, curve = (4.8, 14.4) if inside and compact else (2.6, 13.4)
        base, control = y+rise*side, y+curve*side
        path = f'M {a:.4f} {base:.4f} Q {mid:.4f} {control:.4f} {b:.4f} {base:.4f}'
        label = y+10*scale+_letter_ascent(size) if below else y-10*scale
    if inside:
        label = y+_inside_baseline(size)
    elif below and not lane and scale < 1. and group.get('data-string') == '6':
        # The small staff keeps stems and beams above this baseline, with
        # another 0.3 drawing units left before the smallest possible viewBox.
        label = anchor+11.7
    group[0].set('d', path)
    group[1].set('x', f'{mid:.4f}')
    group[1].set('y', f'{label:.4f}')


def _make_group(event, performance):
    size, scale, weight = (5.6, .405, .56) if performance else (13, 1., 1.55)
    group = ET.Element(NS+'g', {'data-'+attr:str(event[key]) for key,attr in FIELDS.items()})
    ET.SubElement(group, NS+'path', {'stroke':'#111', 'stroke-width':str(weight), 'stroke-linecap':'round',
                                     'fill':'none'})
    label = ET.SubElement(group, NS+'text', {'font-size':str(size), 'font-family':'Arial', 'font-weight':'700',
                                            'text-anchor':'middle', 'fill':'#111', 'stroke':'white',
                                            'stroke-width':str(2*weight), 'paint-order':'stroke fill'})
    label.text = LETTERS[event['kind']]
    return group, scale


def technique_group(event, left, right, y, *, performance=False):
    group, scale = _make_group(event, performance)
    preferred = (event.get('placement', 'above'), event.get('label_position', 'outside'), 0, False)
    choices = event.get('_technique_layout', (preferred, *PLACEMENTS))
    if isinstance(choices, dict):
        tab_top = y - (event['string']-1)*6
        choices = choices['with_chart' if tab_top >= 55 else 'without_chart']
    if '_technique_ink' in event:
        obstacles = _performance_obstacles(event['at'], event['target_at'], right-left, event['_technique_ink'])
        dy = (event['string']-1)*6-y
    else:
        obstacles, dy = (), 0.
    for choice in choices:
        _position(group, left, right, y, scale, choice)
        if (_placement_clear(group, y, scale) and (not obstacles or not _overlap(
                _footprint(group, lambda _, x, z: (x-left, z+dy)), obstacles))):
            return group
    raise ValueError(f'技巧连线与字母缺少净空 {event["id"]}')


def _text_box(text, centre=None, point_size=None):
    x, y = float(text.get('x', 0)), float(text.get('y', 0))
    size = point_size or float(text.get('font-size', 13))
    width = size * sum(1. if ord(c) >= 0x2e80 else .65 for c in text.text)
    anchor = text.get('text-anchor')
    left = x-width if anchor == 'end' else x-width/2 if anchor == 'middle' else x
    if centre is not None or text.get('dominant-baseline') == 'central':
        y = y if centre is None else centre
        return left, y-.43*size, left+width, y+.43*size
    return left, y-.79*size, left+width, y+.08*size


def _intersects(a, b, clearance=.35):
    return (a[0] < b[2]+clearance and b[0] < a[2]+clearance
            and a[1] < b[3]+clearance and b[1] < a[3]+clearance)


def _path_points(path):
    _, move, start, command, stop = re.split(r'([MQL])', path.attrib['d'].strip())
    _check(move == 'M', '技巧连线路径错误')
    points = [tuple(map(_number, pair)) for pair in
              zip(*[iter((start+' '+stop).split())]*2, strict=True)]
    _check(len(points) == (3 if command == 'Q' else 2), '技巧连线路径错误')
    return command, points


def _path_y(points, u):
    if len(points) == 2:
        return points[0][1] + u*(points[1][1]-points[0][1])
    return (1-u)**2*points[0][1] + 2*u*(1-u)*points[1][1] + u*u*points[2][1]


def _letter_clear(points, box, stroke_radius, size, scale, centre, label_y, *, below, inside, low_string):
    if inside:
        a, b = points[0][0], points[-1][0]
        edges = [max(0., min(1., (x-a)/(b-a))) for x in (box[0], box[2])]
        closest = max(_path_y(points, u) for u in edges)
        return abs(label_y-centre-_inside_baseline(size)) < .05 and box[1]-closest > stroke_radius+.10*scale
    outer = _path_y(points, .5) if len(points) == 3 else (max if below else min)(p[1] for p in points)
    gap = box[1]-outer if below else outer-label_y
    return stroke_radius+.10*scale < gap < (16 if below and low_string else 4)*scale


def _placement_clear(group, y, scale):
    _, points = _path_points(group[0])
    if points[0][0] >= points[-1][0]:
        return False
    below = group.get('data-technique-placement') == 'below'
    inside = group.get('data-technique-label') == 'inside'
    lane = int(group.get('data-technique-lane', 0))
    size, label_y = (float(group[1].get(k)) for k in ('font-size', 'y'))
    return _letter_clear(points, _letter_box(group[1]),
                         float(group[0].get('stroke-width'))/2, size, scale,
                         y + (1 if below else -1)*lane*LANE_STEP*scale, label_y, below=below, inside=inside,
                         low_string=scale < 1. and group.get('data-string') == '6' and not lane)


def _line_box(a, b, r=0.):
    return min(a[0], b[0])-r, min(a[1], b[1])-r, max(a[0], b[0])+r, max(a[1], b[1])+r


def _stroke_boxes(points, radius):
    """Use short stroke segments so a curved line does not occupy its whole bounding box."""
    if len(points) == 3:
        a, b, c = points
        count = max(8, ceil((hypot(b[0]-a[0], b[1]-a[1]) + hypot(c[0]-b[0], c[1]-b[1])) / 1.5))
        fractions = (i/count for i in range(count+1))
        points = [((1-u)**2*a[0]+2*u*(1-u)*b[0]+u*u*c[0], _path_y(points, u)) for u in fractions]
    elif len(points) == 2 and points[0][0] != points[1][0] and points[0][1] != points[1][1]:
        a, b = points
        count = max(1, ceil(hypot(b[0]-a[0], b[1]-a[1]) / 1.5))
        points = [(a[0]+i/count*(b[0]-a[0]), a[1]+i/count*(b[1]-a[1])) for i in range(count+1)]
    return [_line_box(a, b, radius) for a, b in zip(points, points[1:])]


def _letter_box(label):
    x, y, size = (float(label.get(k)) for k in ('x', 'y', 'font-size'))
    half = max(5., ceil(.65*size))/2
    return x-half, y-_letter_ascent(size), x+half, y


def _footprint(group, project=lambda element, x, y: (x, y)):
    path, label = group
    _, points = _path_points(path)
    points = [project(path, *p) for p in points]
    origin, edge = project(path, 0, 0), project(path, 0, float(path.get('stroke-width'))/2)
    l, t, r, b = _letter_box(label)
    label_box = _line_box(project(label, l, t), project(label, r, b))
    return [label_box, *_stroke_boxes(points, hypot(edge[0]-origin[0], edge[1]-origin[1]))]


def _overlap(first, second, clearance=.05):
    return any(_intersects(a, b, clearance) for a in first for b in second)


def _arrange(candidates, compatible, *, required=True):
    """Choose the earliest clear combination, backtracking only at occupied lanes."""
    selected = []

    def choose(i):
        if i == len(candidates):
            return True
        for candidate in candidates[i]:
            if all(compatible(candidate, other) for other in selected):
                selected.append(candidate)
                if choose(i+1):
                    return True
                selected.pop()
        return False

    if not all(candidates) or not choose(0):
        if not required:
            return None
        raise ValueError('同一小节的吉他技巧缺少排版净空')
    return selected


def _obstacles(lane, parents, groups, lines=()):
    """Read other ink in a TAB, excluding the six lines and white glyph masks."""
    def project(node, point):
        return _transformed(node, lane, parents, *point)

    for node in lane.iter():
        if (node in groups or parents.get(node) in groups or node.get('class') == 'tab-string-line'
                or not _visible(node, parents)):
            continue
        tag = node.tag.removeprefix(NS)
        if tag == 'text' and (node.text or '').strip() and _painted(node, parents, 'fill'):
            parent = parents[node]
            warped = len(lines) == 6 and abs(lines[1]-lines[0]-18) > .01 and (
                node.get('font-size') == '24' and parent.get('data-string'))
            centre = lines[int(parent.get('data-string'))-1] if warped else None
            l, t, r, b = _text_box(node, centre, 7.4*(lines[1]-lines[0])/6 if warped else None)
            yield _line_box(project(node, (l, t)), project(node, (r, b)))
        elif tag == 'line' and _painted(node, parents, 'stroke'):
            a, b = (project(node, tuple(float(node.get(k+i, 0)) for k in ('x', 'y'))) for i in ('1', '2'))
            yield from _stroke_boxes([a, b], float(node.get('stroke-width', 1))/2)
        elif tag in ('circle', 'ellipse', 'rect') and (
                _painted(node, parents, 'fill') or _painted(node, parents, 'stroke')):
            if tag == 'rect':
                x, y, w, h = (float(node.get(k, 0)) for k in ('x', 'y', 'width', 'height'))
                a, b = (x, y), (x+w, y+h)
            else:
                x, y = (float(node.get(k, 0)) for k in ('cx', 'cy'))
                rx, ry = (float(node.get(k, node.get('r', 0))) for k in ('rx', 'ry'))
                a, b = (x-rx, y-ry), (x+rx, y+ry)
            yield _line_box(project(node, a), project(node, b))
        elif tag == 'path' and _painted(node, parents, 'stroke'):
            try:
                _, points = _path_points(node)
            except (KeyError, ValueError):
                continue
            yield from _stroke_boxes([project(node, p) for p in points], float(node.get('stroke-width', 1))/2)
        elif tag == 'polyline' and _painted(node, parents, 'stroke'):
            values = re.split(r'[s,]+', node.get('points', '').strip())
            pairs = zip(*[iter(map(float, values))]*2, strict=True)
            for a, b in pairwise(project(node, p) for p in pairs):
                yield _line_box(a, b, float(node.get('stroke-width', 1))/2)


def reanchor_techniques(tab, *, viewport=None):
    """Jointly place ordinary TAB marks using the actual mapped coordinates."""
    groups = [g for g in tab.iter(NS+'g') if g.get('data-technique-id')]
    if not groups:
        return
    parents = {e:p for p in tab.iter() for e in p}
    for lane in dict.fromkeys(parents[g] for g in groups):
        links = [g for g in groups if parents[g] is lane]
        heads = {g.get('data-note-id'):g.find(NS+'text') for g in lane
                 if g.get('data-note-id') and g.find(NS+'text') is not None}
        lines = sorted({float(l.get('y1')) for l in lane if l.get('class') == 'tab-string-line'})
        obstacles = list(_obstacles(lane, parents, links, lines))
        candidates = []
        for group in links:
            a, b = (heads[group.get('data-'+side+'-note-id')] for side in ('from', 'to'))
            y = float(a.get('y')) - (0 if a.get('dominant-baseline') == 'central' else 6)
            if len(lines) == 6:
                y = lines[int(group.get('data-string'))-1]
                if group.get('data-string') == '6' and a.get('font-size') == '24' and abs(lines[1]-lines[0]-18) > .01:
                    for head in (a, b):
                        head.set('y', f'{y+(lines[1]-lines[0])/3:.6f}')
            options = []
            left, right = float(a.get('x')), float(b.get('x'))
            for choice in PLACEMENTS:
                _position(group, left, right, y, 1., choice)
                footprint = _footprint(group)
                if (_placement_clear(group, y, 1.) and not _overlap(footprint, obstacles)
                        and (viewport is None or _within(footprint, viewport))):
                    options.append((choice, footprint, left, right, y))
            candidates.append(options)
        selected = _arrange(candidates, lambda a, b: not _overlap(a[1], b[1]))
        for group, (choice, _, left, right, y) in zip(links, selected, strict=True):
            _position(group, left, right, y, 1., choice)


def _within(footprint, viewport):
    a, b, c, d = viewport
    return all(a <= x <= r <= c and b <= y <= s <= d for x, y, r, s in footprint)


def _performance_obstacles(a, b, span, ink):
    # Interior columns may move anywhere between the endpoints. Only the
    # two endpoint offsets are known precisely at this interface.
    return [((span if t == b else 0.)+left, top, (0. if z == a else span)+right, bottom)
            for t, z, left, top, right, bottom in ink if t <= b and z >= a]


def performance_placements(links, notes, actions, bar, durations):
    """Reserve lanes using the beat order and minimum column widths of the frozen printer."""
    from guitar_rhythm_beams import attack_length, beat_origin, beat_ticks, beam_segments, rhythm_symbol
    from measure_row_policy import MINIMUM_NOTE_MM

    gap, bottom = 6., 30.
    attacks = defaultdict(list)
    for n in notes:
        attacks[n['at']].append(n)
    gestures = {e['at']: e for e in actions}
    ticks = sorted(attacks.keys() | gestures.keys())
    duration = bar['end_tick'] - bar['start_tick']
    beat = beat_ticks(bar.get('meter', (4, 4)))
    origin = beat_origin(0, duration, beat, bar.get('pickup'))
    ink, rhythms = [], []
    for at, stop in zip(ticks, [*ticks[1:], duration]):
        column, action = attacks[at], gestures.get(at)
        length = attack_length(at, min((n['length'] for n in column), default=0), stop, origin, beat,
                               {at:action['action_span_ticks']} if action else durations)
        flags, dots = rhythm_symbol(length)
        rhythms.append((at, length, flags, (at-origin)//beat if column else ('silent', at)))
        lowest = (max(n['string'] for n in column)-1)*gap+3 if column else bottom+1
        ink.append((at, at, -.24, lowest, .24, bottom+7.24))
        if action and action['kind'] == 'strum':
            top, low = ((s-1)*gap for s in (min(action['strings']), max(action['strings'])))
            ink.append((at, at, -1.8, top-.4, 1.8, low+.4))
        else:
            for n in column:
                y = (n['string']-1)*gap
                half = 2.85 if n['fret'] < 10 else 5.05
                ink.append((at, at, -half, y-3.65, half, y+2.6))
        if action and (not column or action['kind'] == 'pinch'):
            ink.append((at, at, -2.6, -9., 2.6, -4.9))
        for dot in range(dots if column else 0):
            x = 2.4+dot*1.7
            ink.append((at, at, x-.8, bottom+2.8, x+.8, bottom+4.6))
    for level, at, other in beam_segments(rhythms):
        y = bottom+7-1.8*level
        weight = .5 if other is not None else .4
        ink.append((at, at if other is None else other, 0., y-weight, 2.5 if other is None else 0., y+weight))

    choices = []
    for link in links:
        a, b = link['at'], link['target_at']
        y = (link['string']-1)*gap
        count = sum(a <= t <= b for t in attacks)
        span = max(13.5 if max(link['from_fret'], link['to_fret']) >= 10 else 11.,
                   (count-1)*(MINIMUM_NOTE_MM+.04)*550/194)
        obstacles = _performance_obstacles(a, b, span, ink)
        group, scale = _make_group(link, True)
        options = []
        for placement in PLACEMENTS:
            _position(group, 0., span, y, scale, placement)
            footprint = _footprint(group)
            if (_placement_clear(group, y, scale) and not _overlap(footprint, obstacles)
                    and _within(footprint, (-4., -55., span+4., bottom+12.))):
                vertical = [(0., box[1], 1., box[3]) for box in footprint]
                options.append((a, b, placement, vertical))
        choices.append(options)

    def compatible(left, right):
        return (left[1] <= right[0] or right[1] <= left[0] or not _overlap(left[3], right[3]))

    def plan(top):
        scoped = [[item for item in options if all(box[1] >= top for box in item[3])] for options in choices]
        selected = _arrange(scoped, compatible, required=False)
        if selected is None:
            return [()] * len(links)
        # An alternate is available at draw time only if it clears every
        # other mark's reserved alternatives as well as their first choices.
        reserved = [[mark] for mark in selected]
        for i, options in enumerate(scoped):
            reserved[i].extend(option for option in options if option != selected[i]
                               and all(compatible(option, other) for j, available in enumerate(reserved)
                                       if j != i for other in available))
        return [tuple(mark[2] for mark in options) for options in reserved]

    # The frozen renderer chooses the height only after grouping the rows
    # and chord charts. Both layouts are determined before a flag is drawn.
    short, roomy = plan(-10.), plan(-55.)
    if links and not any(roomy):
        raise ValueError('同一小节的吉他技巧缺少排版净空')
    return [(dict(without_chart=a, with_chart=b), tuple(r for r in ink if r[0] <= t['target_at'] and r[1] >= t['at']))
            for a, b, t in zip(short, roomy, links, strict=True)]


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _number(value):
    result = float(value)
    _check(isfinite(result), '非有限坐标')
    return result


def _local_style(node, name, default=None):
    value, important = node.get(name, default), False
    for declaration in node.get('style', '').split(';'):
        key, sep, text = declaration.partition(':')
        if sep and key.strip().lower() == name:
            significant = bool(re.search(r'!\s*important\s*$', text, re.I))
            if not important or significant:
                value = re.sub(r'!\s*important\s*$', '', text, flags=re.I).strip()
                important = significant
    return value


def _inherited_style(node, parents, name, default):
    while node is not None:
        value = _local_style(node, name)
        if value is not None and value.lower() != 'inherit':
            return value
        node = parents.get(node)
    return default


def _opacity(value):
    return _number(value[:-1])/100 if value.endswith('%') else _number(value)


def _visible(node, parents):
    while node is not None:
        if (_local_style(node, 'display', '').lower() == 'none'
                or _local_style(node, 'visibility', '').lower() in ('hidden', 'collapse')
                or _opacity(_inherited_style(node, parents, 'opacity', '1')
                            if _local_style(node, 'opacity', '1').lower() == 'inherit'
                            else _local_style(node, 'opacity', '1')) <= 0):
            return False
        node = parents.get(node)
    return True


def _painted(node, parents, channel):
    color = _inherited_style(node, parents, channel, 'black' if channel == 'fill' else 'none')
    if color.lower() == 'currentcolor':
        color = _inherited_style(node, parents, 'color', 'black')
    color = re.sub(r'\s+', '', color.lower())
    if (color in ('none', 'transparent', 'white', '#fff', '#ffffff', 'rgb(255,255,255)')
            or re.fullmatch(r'(?:rgba|hsla)\(.+,0(?:\.0+)?\)', color)
            or color.startswith('#') and len(color) in (5, 9) and color[-(1 if len(color) == 5 else 2):] in ('0', '00')):
        return False
    return (_opacity(_inherited_style(node, parents, channel+'-opacity', '1')) > 0
            and (channel != 'stroke' or _number(_inherited_style(node, parents, 'stroke-width', '1').removesuffix('px')) > 0))


def _transformed(element, parent, parents, x, y):
    """Map a point through the scale and translation transforms used by the printers."""
    while element is not parent and element is not None:
        transform = element.get('transform', '')
        parts = re.findall(r'([A-Za-z]+)\s*\(([^()]*)\)', transform)
        _check(not re.sub(r'[A-Za-z]+\s*\([^()]*\)|[\s,]', '', transform), '无效的谱面变换')
        for operation, args in reversed(parts):
            values = [_number(v) for v in re.split(r'[\s,]+', args.strip()) if v]
            if operation == 'translate' and len(values) in (1, 2):
                x, y = x + values[0], y + (values[1] if len(values) == 2 else 0)
            elif operation == 'scale' and len(values) in (1, 2):
                x, y = x * values[0], y * values[-1]
            elif operation == 'matrix' and len(values) == 6 and not (values[1] or values[2]):
                x, y = x * values[0] + values[4], y * values[3] + values[5]
            else:
                raise ValueError('谱面变换不能保持水平弦线')
        element = parents.get(element)
    return x, y


def _check_viewport(root, parents, element, points):
    ancestor = element
    while ancestor is not None:
        if ancestor.tag == NS+'svg' and ancestor.get('viewBox'):
            x, y, width, height = map(_number, re.split(r'[\s,]+', ancestor.get('viewBox').strip()))
            _check(all(x - .05 <= a <= x + width + .05 and y - .05 <= b <= y + height + .05
                       for a, b in (_transformed(element, ancestor, parents, *point) for point in points)),
                   '技巧或端点超出可视谱面')
            # These checks use a single guitar viewport. Nested voice SVGs have their own axis.
            break
        ancestor = parents.get(ancestor)


def read_visible_techniques(root, guitar):
    """Read coordinates and ink from an actual row. Return (visible IDs, geometry errors)."""
    events = {t['id']: t for t in effective_techniques(guitar)}
    parents = {e:p for p in root.iter() for e in p}
    visible, errors = [], []
    occupied = {}
    links = [g for g in root.iter(NS+'g') if g.get('data-technique-id') is not None]

    for group in links:
        identity = group.get('data-technique-id')
        try:
            e = events[identity]
            _check(all(group.get('data-'+attr) == str(e[key]) for key,attr in FIELDS.items()), '技巧与来源不符')
            lane = parents[group]
            heads = {}
            for node in lane:
                if node.get('data-note-id') and node.get('data-continuation') != 'true':
                    heads[node.get('data-note-id')] = (node.find(NS+'text'), int(node.get('data-string')))
                elif node.get('data-technique-note-id'):
                    heads[node.get('data-technique-note-id')] = (node, int(node.get('data-tab').split('/')[2]))
            path, label = group
            _check(_visible(path, parents) and _visible(label, parents), '标记不可见')
            weight = _number(_inherited_style(path, parents, 'stroke-width', '1').removesuffix('px'))
            _check(path.tag == NS+'path' and _painted(path, parents, 'stroke')
                   and _inherited_style(path, parents, 'fill', 'black').lower() == 'none', '连线不可见')
            _check(label.tag == NS+'text' and label.text == LETTERS[e['kind']] and label.get('text-anchor') == 'middle'
                   and _painted(label, parents, 'fill'), '字母有误或不可见')
            coords = []
            for side in ('from','to'):
                text, string = heads[e[side+'_note_id']]
                _check(_visible(text, parents), '技巧端点不可见')
                _check(string == e['string'] and text.text == str(e[side+'_fret'])
                       and _painted(text, parents, 'fill') and _number(text.get('font-size'))>0,
                       '端点不是对应弦的真实品数')
                offset = 2.5 if text.get('data-tab') else 0 if text.get('dominant-baseline') == 'central' else 6
                x, glyph_y = _number(text.get('x')), _number(text.get('y'))
                _check_viewport(root, parents, text, [(x, glyph_y)])
                coords.append(_transformed(text, lane, parents, x, glyph_y - offset))
            (l,y), (r,z) = coords
            size = _number(label.get('font-size'))
            small = bool(text.get('data-tab'))
            unit = .405 if small else 1.
            _check((5.4 <= size <= 6 if small else 12 <= size <= 13) and abs(y-z) < .04, '字号或端点高度有误')
            _check((.45 <= weight <= .70 if small else 1.25 <= weight <= 1.80), '连线线宽有误')
            lines = sorted({_transformed(line, lane, parents, _number(line.get('x1')), _number(line.get('y1')))[1]
                            for line in lane if line.get('class') == 'tab-string-line'})
            if lines:
                _check(len(lines) == 6 and abs(lines[e['string']-1]-y) < .05, '端点偏离实际弦线')
            command, local_points = _path_points(path)
            start_point, end_point = local_points[0], local_points[-1]
            stroke = [start_point, end_point]
            if command == 'Q':
                stroke.append(((start_point[0]+2*local_points[1][0]+end_point[0])/4, _path_y(local_points, .5)))
            radius = weight/2
            _check_viewport(root, parents, path, [(a+dx, b+dy) for a, b in stroke
                                                 for dx in (-radius, radius) for dy in (-radius, radius)])
            x1, y1 = _transformed(path, lane, parents, *start_point)
            points = [_transformed(path, lane, parents, *p) for p in local_points]
            x2, y2 = points[-1]
            mid = (l+r)/2
            _check(l < x1 < x2 < r and abs((x1+x2)/2-mid) < .06
                   and max(x1-l,r-x2) <= (13.2 if max(e['from_fret'],e['to_fret']) >= 10 else 8.6 if small else 7)*unit
                   and min(x1-l,r-x2) >= min(4*unit,.28*(r-l)),
                   '连线与端点间距错误')
            placement = group.get('data-technique-placement', 'above')
            label_position = group.get('data-technique-label', 'outside')
            _check(placement in ('above', 'below') and label_position in ('outside', 'inside')
                   and (placement, label_position) != ('below', 'inside'), '技巧朝向有误')
            below, inside = placement == 'below', label_position == 'inside'
            tier = int(group.get('data-technique-lane', 0))
            _check(0 <= tier <= MAX_LANE, '技巧放置高度有误')
            centre = y+(1 if below else -1)*tier*LANE_STEP*unit
            if e['kind'] == 'slide':
                _check(command == 'L' and (y1-y2)*(e['to_fret']-e['from_fret']) > 0
                       and abs((y1+y2)/2-centre+(10*unit if inside else 0)) < .05
                       and 6*unit < abs(y2-y1) < 11*unit, '滑弦斜线方向或位置错误')
            else:
                side = 1 if below else -1
                _check(command == 'Q' and abs(points[1][0]-mid) < .06 and abs(y1-y2) < .05
                       and 1*unit < side*(y1-centre) < 5*unit
                       and 8*unit < side*(points[1][1]-y1) < 14*unit, '连音弧形状错误')
            text_x, text_y = _number(label.get('x')), _number(label.get('y'))
            ll, lt, lr, lb = _letter_box(label)
            _check_viewport(root, parents, label, [(ll, lt), (lr, lb)])
            label_x, label_y = _transformed(label, lane, parents, text_x, text_y)
            clearance = (_transformed(path, lane, parents, 0, radius)[1] - _transformed(path, lane, parents, 0, 0)[1])
            footprint = _footprint(group, lambda node, x, y: _transformed(node, lane, parents, x, y))
            _check(_letter_clear(points, footprint[0], clearance, size, unit, centre, label_y, below=below,
                                 inside=inside, low_string=small and e['string'] == 6 and not tier), '字母与连线相碰')
            _check(abs(label_x-mid) < .06, '字母没有居中')
            if lane not in occupied:
                occupied[lane] = list(_obstacles(lane, parents, links))
            _check(not _overlap(footprint, occupied[lane]), '技巧与其他技巧或谱面图形相碰')
            occupied[lane].extend(footprint)
            visible.append(identity)
        except (KeyError, TypeError, ValueError, IndexError, AttributeError) as exc:
            errors.append(f'{identity} {exc}')
    heads = {node.get('data-technique-note-id') or node.get('data-note-id') for node in root.iter()
             if node.get('data-continuation') != 'true'}
    for key,e in events.items():
        if e['from_note_id'] in heads and e['to_note_id'] in heads and visible.count(key) != 1:
            errors.append(f'{key} 两端点可见，技巧缺失或重复')
    return visible, errors


def printed_techniques(guitar, bars, displayed):
    events = effective_techniques(guitar)
    if not events:
        return []
    by_bar = {i:relative_rows(events, b['start_tick'], b['end_tick']) for i,b in enumerate(bars,1)}
    def signature(i):
        return sorted((t['at'], t['target_at'], t['kind'], t['string'], t['from_fret'], t['to_fret'],
                       t['from_finger'], t['to_finger']) for t in by_bar[i])
    for i, rows in by_bar.items():
        _check(signature(i) == signature(displayed[i]), f'第 {i} 小节的技巧与共用谱面不符')
    return [t for i in sorted(set(displayed.values())) for t in by_bar[i]]


def verify_techniques(roots, guitar, bars, displayed):
    expected = Counter(t['id'] for t in printed_techniques(guitar, bars, displayed))
    actual = Counter()
    for root in roots:
        ids, errors = read_visible_techniques(root, guitar)
        if errors:
            raise ValueError(str(errors[:4]))
        actual.update(ids)
    if expected != actual:
        raise ValueError(f'击勾滑弦缺失或重复 {expected-actual} {actual-expected}')
    return dict(passed=True, marks=actual.total(), endpoints=2*actual.total(),
                visits=len(effective_techniques(guitar)))


def technique_collisions(page):
    """Check rendered font ink, connecting strokes and other score graphics."""
    return page.evaluate(r"""() => {
        const ctx=document.createElement('canvas').getContext('2d'), issues=[];
        const rows=new Map(), alphabeticBoxes=new Map();
        const painted=(c)=>!['none','transparent','rgb(255, 255, 255)'].includes(c)
            && !/^rgba\(.*(?:, 0|, 0\.0+)\)$/.test(c);
        const visible=(el)=>{
            for(let e=el;e;e=e.parentElement){
                const s=getComputedStyle(e);
                if(s.display==='none'||s.visibility!=='visible'||+s.opacity===0)return false;
            }
            return true;
        };
        const box=(a,b,r=0)=>({left:Math.min(a.x,b.x)-r,right:Math.max(a.x,b.x)+r,
                              top:Math.min(a.y,b.y)-r,bottom:Math.max(a.y,b.y)+r});
        const overlap=(a,b)=>Math.min(a.right,b.right)>Math.max(a.left,b.left)+.05 &&
                              Math.min(a.bottom,b.bottom)>Math.max(a.top,b.top)+.05;
        function ink(t){
            const style=getComputedStyle(t), m=t.getScreenCTM();
            ctx.font=style.fontWeight+' '+style.fontSize+' '+style.fontFamily;
            ctx.textAlign=({'middle':'center','end':'right'})[style.textAnchor]||'left';
            const b=ctx.measureText(t.textContent), a=t.getStartPositionOfChar(0);
            const x=+t.getAttribute('x');
            let y=a.y;
            if(!['auto','alphabetic'].includes(style.dominantBaseline)){
                const key=ctx.font+'\0'+t.textContent;
                if(!alphabeticBoxes.has(key)){
                    const reference=document.createElementNS('http://www.w3.org/2000/svg','text');
                    reference.setAttribute('y','0');
                    reference.style.cssText='dominant-baseline:alphabetic;visibility:hidden';
                    reference.style.font=ctx.font;
                    reference.textContent=t.textContent;
                    t.ownerSVGElement.appendChild(reference);
                    alphabeticBoxes.set(key,reference.getBBox().y);
                    reference.remove();
                }
                y=t.getBBox().y-alphabeticBoxes.get(key);
            }
            const p=new DOMPoint(x-b.actualBoundingBoxLeft,y-b.actualBoundingBoxAscent).matrixTransform(m);
            const q=new DOMPoint(x+b.actualBoundingBoxRight,y+b.actualBoundingBoxDescent).matrixTransform(m);
            return box(p,q);
        }
        function artwork(el){
            const s=getComputedStyle(el), m=el.getScreenCTM(), bounds=[];
            if(!m||!visible(el)||el.classList.contains('tab-string-line'))return bounds;
            const fill=painted(s.fill)&&+s.fillOpacity>0, stroke=painted(s.stroke)&&+s.strokeOpacity>0
                && parseFloat(s.strokeWidth)>0;
            if(el.tagName==='text')return fill&&el.getNumberOfChars()&&el.textContent.trim()?[ink(el)]:[];
            if(fill&&el.tagName!=='line')bounds.push(el.getBoundingClientRect());
            if(stroke){
                const weight=parseFloat(s.strokeWidth)/2*Math.max(Math.hypot(m.a,m.b),Math.hypot(m.c,m.d));
                const length=el.getTotalLength();
                const steps=Math.max(1,Math.ceil(length*Math.max(Math.hypot(m.a,m.b),Math.hypot(m.c,m.d))/.75));
                let prior;
                for(let i=0;i<=steps;i++){
                    const p=el.getPointAtLength(i/steps*length).matrixTransform(m);
                    if(prior)bounds.push(box(prior,p,weight));
                    prior=p;
                }
            }
            return bounds;
        }
        for(const g of document.querySelectorAll('[data-technique-id]')){
            const letter=g.querySelector('text'), path=g.querySelector('path');
            const textBoxes=letter?artwork(letter):[], strokeBoxes=path?artwork(path):[];
            const stroke=path&&getComputedStyle(path);
            if(!textBoxes.length||!strokeBoxes.length||!painted(stroke.stroke)
                    ||+stroke.strokeOpacity===0||parseFloat(stroke.strokeWidth)<=0){
                issues.push([g.dataset.techniqueId,'invisible']);
                continue;
            }
            const row=g.closest('svg.score-staff,.music-row>svg,.score-row>svg')||g.ownerSVGElement;
            const frame=row.getBoundingClientRect();
            const drawing=textBoxes.concat(strokeBoxes);
            if(drawing.some(a=>a.top<frame.top-.05||a.bottom>frame.bottom+.05||
                              a.left<frame.left-.05||a.right>frame.right+.05))
                issues.push([g.dataset.techniqueId,'outside']);
            if(strokeBoxes.some(b=>overlap(textBoxes[0],b)))issues.push([g.dataset.techniqueId,'label/stroke']);
            if(!rows.has(row))rows.set(row,[...row.querySelectorAll('text,line,path,polyline,polygon,rect,circle,ellipse')]
                .map(el=>({el, bounds:el.getBoundingClientRect()})));
            for(const item of rows.get(row)){
                const other=item.el;
                if(other===letter||other===path||other.classList.contains('tab-string-line'))continue;
                const b=item.bounds, margin=2;
                const nearby=drawing.filter(a=>a.left<b.right+margin&&a.right>b.left-margin&&
                                              a.top<b.bottom+margin&&a.bottom>b.top-margin);
                if(!nearby.length)continue;
                if(!item.ink)item.ink=artwork(other);
                const hit=nearby.find(a=>item.ink.some(b=>overlap(a,b)));
                if(hit)issues.push([g.dataset.techniqueId,other.textContent.trim()||other.tagName,hit]);
            }
        }
        return issues;
    }""")
