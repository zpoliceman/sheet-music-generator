"""把原人声谱的完整字形放到反复谱的拍位上。主音、倚音和歌词保持固定字号。"""
from bisect import bisect_left
from collections import defaultdict
from xml.etree import ElementTree as ET

from .layout import prepare_reference
from .notation import NS, text_width, translate_path, warp


# 与手型、六线谱共用的坐标单位。原版主音 28、歌词 26、倚音 19。
from .vertical_profile import VOICE_SCALE, LYRIC_FONT, NUMERAL_FONT
STAFF_HEIGHT = 63


def subdivision_allowance(beat_width, flexible=False, elastic=False):
    if elastic:
        return min(23.,beat_width*.57)
    # 严格排版固定吉他的拨弦点。密集处允许声部一起挪动，整拍仍固定。
    return min(14.,beat_width*.35) if flexible else min(10.,beat_width*.28)


def original_layers(project, bars):
    """在制谱环境调用原有简谱画法。打印环境直接读取同一批矢量图。"""
    from export_timing_revision import local_view, render_row
    from reviewed_bar_boundaries import notation_voice

    events = {e['id']: e for e in notation_voice(project)['events']}
    layers = []
    for bar in bars:
        if 'vocal_measure' in bar and bar['vocal_measure'] is None:
            events.update((e['id'], e) for e in local_view(project, bar)[0]['events'])
        row = ET.fromstring(render_row(project, [bar]))
        layer = next(child for child in row if child.get('data-vocal-pass') == '1')
        words = {}
        sung = False
        for group in layer.iter(NS+'g'):
            if group.get('class') != 'vocal-time-glyph':
                continue
            event = events[group.get('data-event-id')]
            sung |= event.get('pitch_midi') is not None
            lyric = event.get('lyric') or {}
            if group.get('data-part') == '0' and lyric.get('text'):
                x = float(group.find(NS+'text').get('x'))
                words[round(x, 2), lyric['text']] = lyric['character_index']
        for word in layer.iter(NS+'text'):
            if word.get('y') == '171':
                word.set('data-lyric', str(words[round(float(word.get('x')), 2), word.text]))
        cues = []
        for child in row:
            if child.get('data-unpitched-lyric') is not None or child.get('data-pitch-motion'):
                cues.append(ET.tostring(child, encoding='unicode'))
        layers.append(dict(svg=ET.tostring(layer, encoding='unicode'), sung=sung, cues=cues))
    return layers


class VocalMeasure:
    def __init__(self, source, lyric_factor=1.):
        self.source=source
        self.layer = layer = ET.fromstring(source['svg'])
        self.cues = [ET.fromstring(cue) for cue in source['cues']]
        self.sung = source['sung'] or bool(self.cues)
        view_left = float(layer.get('viewBox').split()[0])
        source_left = float(layer.get('x'))
        layer.set('x', str(view_left))
        self.ticks = {}
        self.main_x = {}
        self.attacks = set()
        self.offsets = {}
        groups = [g for g in layer.iter(NS+'g') if g.get('class') == 'vocal-time-glyph']
        for g in groups:
            main = g.find(NS+'text')
            if main.get('font-size')=='28':main.set('font-size',f'{NUMERAL_FONT:g}')
            x = float(main.get('x'))
            tick = int(g.get('data-start-tick'))
            self.ticks[x] = tick
            if g.get('data-grace') == 'false':
                self.main_x[tick] = x
                digit = g.find(NS+'text').text or ''
                if g.get('data-part','0')=='0' and any(c in '1234567' for c in digit):
                    self.attacks.add(tick)
        self.centers = sorted(self.ticks)
        for x, tick in self.ticks.items():
            self.offsets[x] = x - self.main_x[tick]
        for cue in self.cues:
            cue.set('x', str(float(cue.get('x')) - source_left + view_left))
            cue.set('y', '32')
            if cue.get('data-unpitched-lyric'):
                cue.set('data-lyric', cue.get('data-unpitched-lyric'))
        unit = dict(voices=[layer], centers=self.centers, clock_points=self.ticks,
                    left=0, tab=ET.Element(NS+'g'), charts=[])
        for word in layer.iter(NS+'text'):
            if word.get('data-lyric') is not None:
                word.set('font-size', f'{LYRIC_FONT:g}')
        prepare_reference(unit, {})
        for word in [*layer.iter(NS+'text'),*self.cues]:
            if word.get('data-lyric') is not None:
                word.set('font-size',f'{LYRIC_FONT*lyric_factor:.8f}')

        # 原谱为各声部预留的横向空白可收紧。倚音仍在主音左上方，字号保持原值。
        grace_nodes=set()
        by_tick=defaultdict(list)
        for g in layer.iter(NS+'g'):
            if g.get('class')=='vocal-time-glyph':
                glyph=g.find(NS+'text')
                x=float(glyph.get('x'))
                half=text_width(glyph.text or '',float(glyph.get('font-size')))/2
                by_tick[self.ticks[x]].append((x,half))
                if g.get('data-grace')=='true':
                    grace_nodes.update(g.iter())
        for cluster in by_tick.values():
            left=float('inf')
            for x,half in sorted(cluster,reverse=True):
                offset=0. if left==float('inf') else left-half-3.
                self.offsets[x]=offset
                left=offset-half
        # 所有同拍的装饰音保留在主音左方。分行时同时为它们、升降号和歌词留白。
        bands = defaultdict(lambda: defaultdict(lambda: [float('inf'), -float('inf')]))
        def include(band, x, left, right):
            anchor = self.closest(x)
            tick = self.ticks[anchor]
            offset = self.offsets[anchor] + x-anchor
            old = bands[band][tick]
            old[0] = min(old[0], (offset+left)*VOICE_SCALE)
            old[1] = max(old[1], (offset+right)*VOICE_SCALE)
        for e in [*layer.iter(NS+'text'), *self.cues]:
            half = text_width(e.text or '', float(e.get('font-size', 20)))*.5+.8
            band = 'lyric' if e.get('data-lyric') is not None else 'grace' if e in grace_nodes else 'note'
            include(band,float(e.get('x')), -half, half)
        for e in layer.iter(NS+'circle'):
            r = float(e.get('r'))+1
            include('grace' if e in grace_nodes else 'note',float(e.get('cx')), -r, r)
        for e in layer.iter(NS+'line'):
            if e.get('stroke-width') in ('1.7','2'):
                for attr in ('x1','x2'):
                    include('grace' if e in grace_nodes else 'note',float(e.get(attr)), -1, 1)
        self.bounds = []
        self.separations = []
        for values in bands.values():
            marks=sorted((tick,low,high) for tick,(low,high) in values.items())
            self.bounds.extend(marks)
            for (a,_,hi),(b,lo,_) in zip(marks,marks[1:]):
                self.separations.append((a,b,hi-lo+.75))

    def closest(self, x):
        i = bisect_left(self.centers, x)
        return min(self.centers[max(0,i-1):i+1], key=lambda center: abs(x-center))

    def draw(self, x, y, pixels_per_tick, measure, inset, width, positions=None, printed_bar=None):
        positions = positions or {}
        def move(old):
            center = self.closest(old)
            tick = self.ticks[center]
            return positions.get(tick, tick*pixels_per_tick)/VOICE_SCALE + self.offsets[center] + old-center
        layer = warp(self.layer, move)
        # 把上方的装饰整体靠近主音。倚音的八度点和时值线跟随倚音一起移动。
        for group in layer.iter(NS+'g'):
            if group.get('class')=='vocal-time-glyph' and group.get('data-grace')=='true':
                group.set('transform','translate(0 14)')
        for mark in layer.iter(NS+'line'):
            if mark.get('stroke-width')=='1.4' and mark.get('y1')==mark.get('y2') and mark.get('y1') in ('145','150','155'):
                mark.set('y1',str(float(mark.get('y1'))-7))
                mark.set('y2',mark.get('y1'))
        for dot in layer.iter(NS+'circle'):
            if dot.get('cy')=='137':
                dot.set('cy','133')
        # 跨小节的连线要落到新小节线内侧；弧高和音符自己的装饰沿用原图。
        left=(1.5-inset)/VOICE_SCALE
        right=(width-inset-1.5)/VOICE_SCALE
        for src,dst in zip(self.layer.iter(NS+'path'),layer.iter(NS+'path')):
            dst.set('d',translate_path(src.get('d'),lambda old:max(left,min(right,move(old))),lambda yy:yy))
        # 唱字及其延长横线属于同一行，收紧行距时须一起移动。
        for word in layer.iter(NS+'text'):
            if word.get('data-lyric') is not None and word.get('y')=='171':
                word.set('data-lyric-band','')
        for mark in layer.iter(NS+'line'):
            if mark.get('y1')==mark.get('y2')=='177':
                mark.set('data-lyric-band','')
        for parent in layer.iter():
            for child in list(parent):
                if (child.tag == NS+'line' and child.get('x1') == child.get('x2')
                        and child.get('y1') == '88' and child.get('y2') == '180'):
                    parent.remove(child)
        for cue in self.cues:
            layer.append(warp(cue, move))
        layer.tag = NS+'g'
        layer.attrib = {'class':'native-voice','data-source-bar':str(measure),'data-print-bar':str(printed_bar or measure),
                        'transform':f'translate({x:.4f} {y:.4f}) scale({VOICE_SCALE})'}
        return ET.tostring(layer,encoding='unicode')


READ_VOICE = """() => [...document.querySelectorAll('.native-voice')].map(layer=>{
    const glyphs=[...layer.querySelectorAll('.vocal-time-glyph')], staff=layer.closest('svg');
    const onsets=new Map(glyphs.filter(g=>g.dataset.grace==='false').map(g=>[g.dataset.startTick,g.querySelector('text')]));
    const hits=glyphs.map(g=>{
        const t=g.querySelector('text'), main=onsets.get(g.dataset.startTick), pt=t.getBBox();
        if(!main || (g.dataset.grace==='true' && !(pt.x+pt.width<main.getBBox().x &&
            t.getBoundingClientRect().top<main.getBoundingClientRect().top && +t.getAttribute('font-size')<+main.getAttribute('font-size'))))
            throw Error('倚音没有排在所属主音的左上方：'+g.dataset.eventId);
        return [g.dataset.eventId,g.dataset.part,g.dataset.grace,t.textContent,+t.getAttribute('font-size')];
    });
    for(const selector of ['.vocal-time-glyph text','[data-lyric]']){
        const marks=[...layer.querySelectorAll(selector)].map(t=>t.getBoundingClientRect()).sort((a,b)=>a.left-b.left);
        for(let j=1;j<marks.length;j++)if(marks[j].left<marks[j-1].right-.3 && marks[j].top<marks[j-1].bottom-.3 &&
            marks[j-1].top<marks[j].bottom-.3)throw Error('简谱同一行字形相叠：'+layer.dataset.sourceBar);
    }
    const transform=layer.transform.baseVal.getItem(0).matrix;
    const scale=layer.transform.baseVal.numberOfItems===1 ? transform.a : layer.transform.baseVal.getItem(1).matrix.a;
    const columns=[...onsets].map(([tick,t])=>[+tick,+t.getAttribute('x')*scale]);
    const edge=staff.querySelector('[data-tab-barline="'+layer.dataset.printBar+'"]'), clock=JSON.parse(edge.dataset.columns);
    if(Math.abs(transform.e- +edge.dataset.beatOrigin)>.03 ||
        columns.some(([tick,x])=>Math.abs(x-(clock[tick] ?? tick*+staff.dataset.tickScale))>.03))
        throw Error('人声与吉他没有对准同一拍：'+layer.dataset.sourceBar);
    return {bar:+layer.dataset.sourceBar,glyphs:hits,columns,elastic:edge.dataset.elastic==="1",origin:transform.e,scale:+staff.dataset.tickScale,
            words:[...layer.querySelectorAll('[data-lyric]')].map(t=>[t.dataset.lyric,t.textContent]),
            arcs:layer.querySelectorAll('path').length,dots:layer.querySelectorAll('circle').length,lines:layer.querySelectorAll('line').length};
})"""


def verify_voice(native, printed, bars, form):
    seen=set()
    counts=dict(glyphs=0,graces=0,arcs=0)
    common={}
    displayed={s+j:b['starts'][0]+j for b in form['blocks'] for s in b['starts'] for j in range(b['length'])}
    for row in printed:
        i=row['bar']-1
        if i in seen:raise ValueError(f'第{i+1}小节的人声印了两次')
        seen.add(i)
        beat=1920//bars[i]['meter'][1]
        if bars[i]['meter'][1]==8 and bars[i]['meter'][0]%3==0:
            beat*=3
        last=-float('inf')
        for tick,x in sorted(row['columns']):
            limit=subdivision_allowance(beat*row['scale'],True,True) if row.get('elastic') else (
                0. if tick%beat==0 else subdivision_allowance(beat*row['scale'],True))
            if abs(x-tick*row['scale'])>limit+.03 or x<=last:
                raise ValueError(f'第{i+1}小节人声起音与拍位不符')
            key=(displayed[i],tick)
            at=row['origin']+x
            if abs(common.setdefault(key,at)-at)>.03:
                raise ValueError(f'第{i+1}小节各遍同拍的人声没有对齐')
            last=x
        source=native[i]
        layer=ET.fromstring(source['svg'])
        groups=[g for g in layer.iter(NS+'g') if g.get('class')=='vocal-time-glyph']
        expected=[[g.get('data-event-id'),g.get('data-part'),g.get('data-grace'),
                   g.find(NS+'text').text,int(g.find(NS+'text').get('font-size'))] for g in groups]
        cues=[ET.fromstring(s) for s in source['cues']]
        words=[[e.get('data-lyric'),e.text] for e in layer.iter(NS+'text') if e.get('data-lyric') is not None]
        words.extend([e.get('data-unpitched-lyric'),e.text] for e in cues if e.get('data-unpitched-lyric') is not None)
        lines=[e for e in layer.iter(NS+'line') if not (e.get('x1')==e.get('x2') and e.get('y1')=='88' and e.get('y2')=='180')]
        if (expected!=row['glyphs'] or words!=row['words'] or len(lines)!=row['lines']
                or len(list(layer.iter(NS+'path')))!=row['arcs'] or len(list(layer.iter(NS+'circle')))!=row['dots']):
            raise ValueError(f'第{i+1}小节印出的音符、歌词或装饰与原简谱不符')
        counts['glyphs']+=len(expected)
        counts['graces']+=sum(g[2]=='true' for g in expected)
        counts['arcs']+=row['arcs']
    if any(i not in seen for i,s in enumerate(native) if s['sung'] or s['cues']):
        raise ValueError('共用谱行漏印了一遍演唱')
    return counts
