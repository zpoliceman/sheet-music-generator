"""Stroke and independently read the two visible fret numbers, connecting stroke and label."""
from collections import Counter
from math import isfinite
import re
from xml.etree import ElementTree as ET

from guitar_performance_actions import effective_techniques, relative_rows

NS = '{http://www.w3.org/2000/svg}'
ET.register_namespace('', NS[1:-1])
LETTERS = {'hammer_on': 'H', 'pull_off': 'P', 'slide': 'S'}
FIELDS = {'id': 'technique-id', 'kind': 'technique-kind', 'from_note_id': 'from-note-id',
          'to_note_id': 'to-note-id', 'string': 'string', 'from_fret': 'from-fret', 'to_fret': 'to-fret'}


def _position(group, left, right, y, scale):
    # Keep the stroke inside the two fret numbers, including two-digit frets.
    wide = any(int(group.get('data-'+k+'-fret')) >= 10 for k in ('from','to'))
    inset = min((right-left)*.37, scale*13) if wide else min((right-left)*.32, scale*6.6)
    a, b, mid = left+inset, right-inset, (left+right)/2
    if group.get('data-technique-kind') == 'slide':
        dy = 4.3 * scale * (1 if int(group.get('data-to-fret')) > int(group.get('data-from-fret')) else -1)
        path = f'M {a:.4f} {y+dy:.4f} L {b:.4f} {y-dy:.4f}'
        label = y-6.7*scale
    else:
        base, control = y-2.6*scale, y-13.4*scale
        path = f'M {a:.4f} {base:.4f} Q {mid:.4f} {control:.4f} {b:.4f} {base:.4f}'
        label = y-10*scale
    group[0].set('d', path)
    group[1].set('x', f'{mid:.4f}')
    group[1].set('y', f'{label:.4f}')


def technique_group(event, left, right, y, *, performance=False):
    size, scale, weight = (5.6, .405, .56) if performance else (13, 1., 1.55)
    group = ET.Element(NS+'g', {'data-'+attr:str(event[key]) for key,attr in FIELDS.items()})
    ET.SubElement(group, NS+'path', {'stroke':'#111', 'stroke-width':str(weight), 'stroke-linecap':'round',
                                     'fill':'none'})
    label = ET.SubElement(group, NS+'text', {'font-size':str(size), 'font-family':'Arial', 'font-weight':'700',
                                            'text-anchor':'middle', 'fill':'#111', 'stroke':'white',
                                            'stroke-width':str(2*weight), 'paint-order':'stroke fill'})
    label.text = LETTERS[event['kind']]
    _position(group, left, right, y, scale)
    return group


def reanchor_techniques(tab):
    """The printer maps each column separately. Use both mapped centres for the midpoint."""
    heads = {g.get('data-note-id'):g.find(NS+'text') for g in tab.iter(NS+'g') if g.get('data-note-id')}
    lines = sorted({float(l.get('y1')) for l in tab if l.get('class') == 'tab-string-line'})
    for group in tab.iter(NS+'g'):
        if group.get('data-technique-id'):
            a, b = (heads[group.get('data-'+side+'-note-id')] for side in ('from', 'to'))
            y = float(a.get('y'))
            if len(lines) == 6:
                y = lines[int(group.get('data-string'))-1]
            elif a.get('dominant-baseline') != 'central':
                y -= 6
            _position(group, float(a.get('x')), float(b.get('x')), y, 1.)


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _number(value):
    result = float(value)
    _check(isfinite(result), '非有限坐标')
    return result


def read_visible_techniques(root, guitar):
    """Read coordinates and ink from an actual row. Return (visible IDs, geometry errors)."""
    events = {t['id']: t for t in effective_techniques(guitar)}
    parents = {e:p for p in root.iter() for e in p}
    visible, errors = [], []

    def check_visible(element):
        while element is not None:
            style = element.get('style','').lower().replace(' ', '')
            _check(element.get('visibility') not in ('hidden','collapse') and element.get('display') != 'none'
                   and _number(element.get('opacity',1)) > 0 and not re.search(
                       r'display:none|visibility:hidden|opacity:0(?:;|$)', style), '标记不可见')
            element = parents.get(element)

    for group in root.iter(NS+'g'):
        identity = group.get('data-technique-id')
        if identity is None:
            continue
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
            check_visible(path)
            check_visible(label)
            _check(path.tag == NS+'path' and path.get('stroke') not in (None,'none','white','#fff')
                   and _number(path.get('stroke-width')) > 0 and path.get('fill') == 'none', '连线不可见')
            _check(label.tag == NS+'text' and label.text == LETTERS[e['kind']] and label.get('text-anchor') == 'middle'
                   and label.get('fill') not in ('none','white','#fff'), '字母有误')
            coords = []
            for side in ('from','to'):
                text, string = heads[e[side+'_note_id']]
                check_visible(text)
                _check(string == e['string'] and text.text == str(e[side+'_fret'])
                       and text.get('fill') not in ('none','white','#fff') and _number(text.get('font-size'))>0,
                       '端点不是对应弦的真实品数')
                offset = 2.5 if text.get('data-tab') else 0 if text.get('dominant-baseline') == 'central' else 6
                coords.append((_number(text.get('x')), _number(text.get('y'))-offset))
            (l,y), (r,z) = coords
            size = _number(label.get('font-size'))
            small = bool(text.get('data-tab'))
            unit = .405 if small else 1.
            _check((5.4 <= size <= 6 if small else 12 <= size <= 13) and abs(y-z) < .04, '字号或端点高度有误')
            lines = sorted({_number(line.get('y1')) for line in lane if line.get('class') == 'tab-string-line'})
            if lines:
                _check(len(lines) == 6 and abs(lines[e['string']-1]-y) < .05, '端点偏离实际弦线')
            data = re.split(r'([MQL])', path.attrib['d'].strip())
            _, move, start, command, rest = data
            x1, y1 = map(_number, start.split())
            points = list(map(_number, rest.split()))
            x2, y2 = points[-2:]
            mid = (l+r)/2
            _check(move == 'M' and l < x1 < x2 < r and abs((x1+x2)/2-mid) < .06
                   and max(x1-l,r-x2) <= (13.2 if max(e['from_fret'],e['to_fret'])>=10 else 7)*unit
                   and min(x1-l,r-x2) >= min(4*unit,.28*(r-l)),
                   '连线与端点间距错误')
            if e['kind'] == 'slide':
                _check(command == 'L' and len(points) == 2 and (y1-y2)*(e['to_fret']-e['from_fret']) > 0
                       and abs((y1+y2)/2-y) < .05 and 6*unit < abs(y2-y1) < 11*unit, '滑弦斜线方向或位置错误')
                top = min(y1,y2)
            else:
                _check(command == 'Q' and len(points) == 4 and abs(points[0]-mid) < .06 and abs(y1-y2) < .05
                       and 1*unit < y-y1 < 5*unit and 8*unit < y1-points[1] < 14*unit, '连音弧形状错误')
                top = (y1+points[1])/2
            _check(abs(_number(label.get('x'))-mid) < .06 and .6*unit < top-_number(label.get('y')) < 4*unit,
                   '字母没有居中或与连线相碰')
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
        return [(t['at'], t['target_at'], t['kind'], t['string'], t['from_fret'], t['to_fret'],
                 t['from_finger'], t['to_finger']) for t in by_bar[i]]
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
    """Use actual font ink in screen coordinates after pagination and label placement."""
    return page.evaluate("""() => {
        const ctx=document.createElement('canvas').getContext('2d'), issues=[];
        function ink(t){
            const style=getComputedStyle(t), m=t.getScreenCTM();
            ctx.font=style.fontWeight+' '+style.fontSize+' '+style.fontFamily;
            ctx.textAlign=({'middle':'center','end':'right'})[style.textAnchor]||'left';
            const b=ctx.measureText(t.textContent), a=t.getStartPositionOfChar(0);
            const x=+t.getAttribute('x'), y=a.y;
            const p=new DOMPoint(x-b.actualBoundingBoxLeft,y-b.actualBoundingBoxAscent).matrixTransform(m);
            const q=new DOMPoint(x+b.actualBoundingBoxRight,y+b.actualBoundingBoxDescent).matrixTransform(m);
            return {left:p.x,right:q.x,top:p.y,bottom:q.y};
        }
        for(const g of document.querySelectorAll('[data-technique-id]')){
            const letter=g.querySelector('text'), a=ink(letter);
            const row=g.closest('svg.score-staff,.music-row>svg'), frame=row.getBoundingClientRect();
            if(a.top<frame.top-.05||a.left<frame.left||a.right>frame.right)
                issues.push([g.dataset.techniqueId,'outside',a]);
            for(const other of row.querySelectorAll('text')){
                if(other===letter||!other.getNumberOfChars()||!other.textContent.trim())continue;
                const box=other.getBoundingClientRect();
                if(box.left>=a.right||box.right<=a.left||box.bottom<=a.top||box.top>=a.bottom)continue;
                const b=ink(other);
                if(Math.min(a.right,b.right)>Math.max(a.left,b.left)+.05 &&
                   Math.min(a.bottom,b.bottom)>Math.max(a.top,b.top)+.05)
                    issues.push([g.dataset.techniqueId,other.textContent,a,b]);
            }
        }
        return issues;
    }""")
