"""弹唱反复版。每个共用小节只印一行吉他，各遍不同的演唱仍对准实际拍位。"""
from .vertical_profile import SIDE_MM, TOP_MM, BOTTOM_MM, PLACE_LABELS, paginate, diagram, txt, line, REFERENCE_WIDTH, REFERENCE_MM, STRING_STEP, LABEL_FONT, FRET_FONT, SYSTEM_GAP_MM, VOICE_STEP_MM, FIRST_VOICE_MM, system_height_mm
from platform_runtime import CHROME
from guitar_capo import capo_at
from guitar_tab_marks import grip_tab_mark, guide_span_at
from guitar_rhythm_beams import attack_length, beat_origin, beat_ticks, beam_segments, rhythm_symbol, verified_attack_durations
from measure_row_policy import MINIMUM_NOTE_MM
from .performance_voice import VocalMeasure, original_layers, STAFF_HEIGHT, VOICE_SCALE, READ_VOICE, verify_voice, subdivision_allowance
from .performance_route import ReadingRoute, confirmed_form, four_bar_form
from .performance_signs import StaffSigns, read_signs
from collections import defaultdict,Counter
from html import escape
from itertools import groupby
from xml.etree import ElementTree as ET
from guitar_technique_notation import technique_group, verify_techniques, technique_collisions
from pathlib import Path
import json
import re
import zipfile

WIDTH=REFERENCE_WIDTH
LEFT=17.
RIGHT=6.
BAR_GAP=.85
ROW_TAIL=14.
INK='#192321'
MUTED='#495d56'


def pass_number(block,visit):
    return visit+(2 if block['name']=='副歌后半' else 1)


def grip_key(grip):
    return grip['name'],grip['capo'],tuple(sorted((int(s),f) for s,f in grip['frets'].items())),tuple(grip.get('barre') or ())


def route_measures(form):
    if 'route' not in form:
        yield from range(len(form['measures']))
    else:
        for step in form['route']:
            block = form['blocks'][step['block']]
            start = block['starts'][step['visit']]
            yield from range(start, start+block['length'])


def grip_windows(form, bars, guitar, harmony=()):
    """Track the playable grip at each physical visit, including a continued prefix."""
    windows = [[] for _ in bars]
    previous_end, previous_grip = None, None
    capos = guitar.get('configuration', {}).get('capo_segments', [])
    chords = [dict(start=h['start_tick'],end=h['end_tick'],name=h['name']) for h in
              sorted(harmony, key=lambda chord: chord['start_tick'])]
    sounding = []
    for chord in chords:
        if chord['name'] != 'N.C.':
            if sounding and sounding[-1]['end'] == chord['start']:
                sounding[-1]['end'] = chord['end']
            else:
                sounding.append(dict(start=chord['start'],end=chord['end']))

    for i in route_measures(form):
        start, end = bars[i]['start_tick'], bars[i]['end_tick']
        duration = end-start
        events = form['measures'][i]['grips']
        first = events[0]['at'] if events else duration
        before, after = guide_span_at(chords,start-1), guide_span_at(chords,start)
        continues = (before and after and before['name'] == after['name'] != 'N.C.') if chords else events
        intervals = []
        if first and previous_end == start and previous_grip and continues:
            stop = min(first, after['end']-start) if after else first
            intervals.append((0, stop, previous_grip, False))
        for j, event in enumerate(events):
            next_at = events[j+1]['at'] if j+1 < len(events) else duration
            intervals.append((event['at'], min(event.get('end_at', next_at), next_at), event['grip'], True))

        for at, stop, grip, draw in intervals:
            # A grip may start in the preceding measure. Marks are relative to
            # this visit, so never carry an old beat's explicit frets forward.
            if '_technique_marks' in grip or form['measures'][i].get('techniques'):
                marks=defaultdict(list)
                for t in form['measures'][i].get('techniques', ()):
                    marks[t['at']].append((t['string'],t['from_fret']))
                    marks[t['target_at']].append((t['string'],t['to_fret']))
                grip=dict(grip,_technique_marks=marks)
            capo = capo_at(guitar, start+at)
            if grip.get('capo', capo) != capo:
                continue
            stop = min([stop, *(s['start_tick']-start for s in capos
                               if at < s['start_tick']-start < stop and int(s['capo_fret']) != capo)])
            # Legacy grip events may lack a stop even where source harmony stops.
            if chords and not form.get('reconciled_harmony_digest'):
                run = guide_span_at(sounding,start+at)
                if not run:
                    continue
                stop = min(stop, run['end']-start)
            if at < stop:
                windows[i].append(dict(start=at, end=stop, grip=grip, draw=draw))
        previous_end = end
        previous_grip = windows[i][-1]['grip'] if windows[i] and windows[i][-1]['end'] == duration else None
    return windows


def performance_tab_mark(windows, visits, at, string, fret):
    spans = [guide_span_at(windows[i], at) for i in visits]
    grip = spans[0]['grip'] if spans and spans[0] else None
    if grip is not None and any(s is None or grip_key(s['grip']) != grip_key(grip) for s in spans[1:]):
        grip = None
    return grip_tab_mark(grip, string, fret)


def grip_changes(form, bars, windows):
    """沿实际演奏顺序记下换手点；同一印刷位置可能只在某一遍需要换手。"""
    previous=None
    previous_end=None
    changes=[set() for _ in bars]
    entrances={s for block in form['blocks'] if len(block['starts'])>1 for s in block['starts']} if form.get('shared_original_picking')==2 else set()
    for i in route_measures(form):
        if i in entrances:previous=None
        start=bars[i]['start_tick']
        for event in windows[i]:
            key=grip_key(event['grip'])
            if event['draw'] and (key!=previous or previous_end!=start+event['start']):
                changes[i].add(event['start'])
            previous=key
            previous_end=start+event['end']
    return changes


def row_charts(block,begin,end,form,bars,changes,inset=4.1,tail=0.,staff_width=WIDTH,columns=None):
    starts=block['starts']
    main=starts[0]
    first=bars[main+begin]['start_tick']
    length=bars[main+end-1]['end_tick']-first
    events=[]
    for offset in range(begin,end):
        i=main+offset
        for h in form['measures'][i]['grips']:
            at=h['at']
            visits=[pass_number(block,v) for v,s in enumerate(starts) if at in changes[s+offset]]
            if not visits:continue
            caption='' if len(visits)==len(starts) else '第'+'、'.join(map(str,visits))+'遍'
            events.append((i,at,bars[i]['start_tick']-first+at,h['grip'],caption))
    right=RIGHT
    if not form.get('align_staff_ends') and events and (length-events[-1][2])*(staff_width-LEFT-right)/length<22:
        right=22.
    scale=(staff_width-LEFT-right-tail)/length
    placed=[]
    for i,at,tick,grip,caption in events:
        x=LEFT+inset+tick*scale
        if columns:
            x+=columns[i-main-begin].get(at,at*scale)-at*scale
        placed.append((i,at,grip,caption,x,0))
    height=(46 if any(item[3] for item in placed) else 39) if placed else 0
    return placed,scale,right,height


def chart_half_width(grip,caption):
    # 图本身宽 25，边弦上的指点伸出约 2；高把位的数字另留空间。
    base=18.5 if min((f for f in grip['frets'].values() if f>0),default=1)>1 and max(grip['frets'].values(),default=0)>4 else 14.5
    return max(base,2.8*len(grip['name']),3.2*len(caption))



def tab_half_width(note):
    return max(2.8,len(str(note.get('fret',0)))*2.35)+.5


def place_subdivisions(voices, measure, duration, beat, scale, right_edge=None, flexible=False, chart_widths=None, next_chart_left=None, elastic=False):
    """先固定整拍。需要挪动拍内短音时，同拍的拨弦、换手和演唱一起移动。"""
    fixed = {0, duration, *range(0, duration, beat)}
    attacks={n['at'] for n in measure['notes']} | {h['at'] for h in measure['grips']}
    beat_ticks=sorted(fixed)
    if elastic:
        fixed={0,duration}
    if not flexible:
        fixed.update(attacks)
    ticks = sorted(set(beat_ticks).union(attacks,*(v.main_x for v in voices)))
    # 限制光学调整量，使短音仍在所属拍内，也不越过前后任何一个音。
    allowance = subdivision_allowance(beat*scale,flexible,elastic)
    latest = {t: t*scale + (0. if t in fixed else allowance) for t in ticks}
    earliest = {t: t*scale - (0. if t in fixed else allowance) for t in ticks}
    if right_edge is not None:
        for note in measure['notes']:
            t=note['at']
            latest[t]=min(latest[t],right_edge-tab_half_width(note))
    following = {t: {} for t in ticks}
    for a,b in zip(ticks,ticks[1:]):
        following[a][b] = min(.8, (b-a)*scale)
    for t in measure.get('techniques', ()):
        a,b=t['at'],t['target_at']
        gap=13.5 if max(t['from_fret'], t['to_fret'])>=10 else 11.
        following[a][b]=max(following[a].get(b,0.),gap)
    if elastic:
        for a,b in zip(beat_ticks,beat_ticks[1:]):
            following[a][b]=max(following[a].get(b,0.),(b-a)*scale*.55)
    diagrams=sorted((chart_widths or {}).items())
    for (a,half_a),(b,half_b) in zip(diagrams,diagrams[1:]):
        following[a][b]=max(following[a].get(b,0.),half_a+half_b+1.5)
    if diagrams and next_chart_left is not None:
        tick,half=diagrams[-1]
        latest[tick]=min(latest[tick],next_chart_left-half-1.5)
    for voice in voices:
        if right_edge is not None:
            for tick,_,right in voice.bounds:
                latest[tick]=min(latest[tick],right_edge-right-BAR_GAP)
        for a,b,gap in voice.separations:
            following[a][b] = max(following[a].get(b,0.), gap-(.3 if flexible else 0.))
    if flexible:
        # 同一弦上的数字和 × 都须留出字宽。
        strings=defaultdict(list)
        for n in measure['notes']:
            strings[n['string']].append((n['at'],2*(tab_half_width(n)-.5)))
        for notes in strings.values():
            notes.sort()
            for (a,w),(b,v) in zip(notes,notes[1:]):
                if b>a:
                    following[a][b]=max(following[a].get(b,0.),(w+v)/2+.6)
    minimum = (MINIMUM_NOTE_MM + .04) * WIDTH / REFERENCE_MM
    lanes = [{n['at'] for n in measure['notes']}, *(v.attacks for v in voices)]
    for lane in lanes:
        onset = sorted(lane)
        for a,b in zip(onset,onset[1:]):
            following[a][b] = max(following[a].get(b,0.), minimum)
        if onset:
            # The next measure begins at its beat origin or later.
            latest[onset[-1]] = min(latest[onset[-1]], duration*scale-minimum)
    for t in reversed(ticks):
        for other,gap in following[t].items():
            latest[t] = min(latest[t], latest[other]-gap)
        if earliest[t] > latest[t]+1e-7:
            return None
    positions = {}
    for t in ticks:
        x = max(earliest[t], min(t*scale, latest[t]))
        if x > latest[t]+1e-7:
            return None
        positions[t] = x
        for other,gap in following[t].items():
            earliest[other] = max(earliest[other], x+gap)
    return positions


def fit_row(block, first, end, form, bars, voices, changes, width, flexible=False, elastic=False):
    tail = ROW_TAIL
    placed,scale,_,_ = row_charts(block,first,end,form,bars,changes,tail=tail,staff_width=width)
    chart_widths=defaultdict(dict)
    for i,at,grip,caption,_,_ in placed:
        chart_widths[i][at]=chart_half_width(grip,caption)
    next_chart_left=None
    size=end-first
    before=[float('-inf')]*(size+1)
    after=[float('inf')]*(size+1)
    columns=[None]*size
    starts=[s for s in block['starts'] if any(v.sung for v in voices[s+first:s+end])]
    # 下一小节首音及其升降号先占好位置，上一小节的末音才知道竖线可画在哪里。
    for j in reversed(range(size)):
        i=block['starts'][0]+first+j
        bar=bars[i]
        duration=bar['end_tick']-bar['start_tick']
        beat=1920//bar['meter'][1]
        if flexible and bar['meter'][1]==8 and bar['meter'][0]%3==0:
            beat*=3
        layers=[voices[s+first+j] for s in starts]
        measure=form['measures'][i]
        edge=duration*scale+after[j+1] if j+1<size else None
        if form.get('shared_original_picking') and len(block['starts'])>1:
            layers_of_tab=[form['measures'][start+first+j] for start in block['starts']]
            measure={k:[e for m in layers_of_tab for e in m[k]] for k in ('notes','grips')}
        if next_chart_left is not None:
            next_chart_left+=duration*scale
        marks=place_subdivisions(layers,measure,duration,beat,scale,edge,flexible,chart_widths[i],next_chart_left,elastic)
        if marks is None:
            return None
        columns[j]=marks
        if chart_widths[i]:
            at=min(chart_widths[i])
            next_chart_left=marks[at]-chart_widths[i][at]
        for voice in layers:
            for tick,left,right in voice.bounds:
                after[j]=min(after[j],marks[tick]+left-BAR_GAP)
                before[j+1]=max(before[j+1],marks[tick]+right+BAR_GAP-duration*scale)
        for note in measure['notes']:
            after[j]=min(after[j],marks[note['at']]-tab_half_width(note))
            before[j+1]=max(before[j+1],marks[note['at']]-duration*scale+tab_half_width(note))
    inset=max(8.,-after[0])
    if inset+before[-1]>tail or any(a>b+1e-7 for a,b in zip(before[1:-1],after[1:-1])):
        return None
    offsets=[max(a,min(-7.,b))+inset for a,b in zip(before[1:-1],after[1:-1])]
    charts=row_charts(block,first,end,form,bars,changes,inset,tail,width,columns)
    if any(x+max(16,2.8*len(g['name']))>width for _,_,g,_,x,_ in charts[0]):
        return None
    return end,inset,tail,[0.,*offsets,tail],columns,width


def four_bar_rows(order,form,bars,voices,changes,staff_width,signs=None):
    """按纸上阅读次序接排。每行先试四小节，过段照样续排，只有实际排不下才换行。"""
    cells=[(k,j) for k in order for j in range(form['blocks'][k]['length'])]

    def fit_group(k,first,end,width):
        args=(form['blocks'][k],first,end,form,bars,voices,changes,width)
        return (fit_row(*args) or fit_row(*args,flexible=True) or
                fit_row(*args,flexible=True,elastic=True))

    rests=set(form.get('full_bar_rests',()))
    def group_key(cell):
        k,j=cell
        return k,all(start+j in rests for start in form['blocks'][k]['starts'])
    def try_row(batch, cuts=()):
        spans=[]
        def segment(item):
            position, cell = item
            return sum(cut <= position for cut in cuts), group_key(cell)

        for (_, (k, silent)), members in groupby(enumerate(batch), key=segment):
            indices = [cell[1] for _, cell in members]
            a,z=indices[0],indices[-1]+1
            block=form['blocks'][k];start=block['starts'][0]
            length=bars[start+z-1]['end_tick']-bars[start+a]['start_tick']
            # 全小节休止只有一个居中的休止符，可接到上一行剩余的位置。
            spans.append((k,a,z,length*.22 if silent else length))
        space=staff_width-4*(len(spans)-1)-sum((signs.padding(k) if signs else 0) for k,_,z,_ in spans
                                                if z==form['blocks'][k]['length'])
        overhead=LEFT+ROW_TAIL+22
        net=space-overhead*len(spans)
        if net<=0:return None
        total=sum(duration for _,_,_,duration in spans)
        widths=[overhead+net*duration/total for _,_,_,duration in spans]
        def layout(widths):
            row=[]
            for (k,a,z,_),w in zip(spans,widths):
                fit=fit_group(k,a,z,w)
                if fit is None:return None
                row.append((k,a,fit))
            return row
        row=layout(widths)
        if row is not None or len(spans)==1:return row
        # 一房、二房和新唱段相邻时，先实测两侧各需多少空间，再分配剩余行宽。
        minimum=[]
        for k,a,z,_ in spans:
            lo,hi=overhead,space
            if not fit_group(k,a,z,hi):return None
            for _ in range(13):
                w=(lo+hi)/2
                if fit_group(k,a,z,w):hi=w
                else:lo=w
            minimum.append(hi)
        extra=space-sum(minimum)
        if extra<0:return None
        return layout([w+extra*duration/total for w,(_,_,_,duration) in zip(minimum,spans)])

    from .lyric_fit import NORMAL_PT,fit_lyric_rows
    from functools import lru_cache
    original=voices
    @lru_cache(None)
    def scaled(i,points):
        return VocalMeasure(original[i].source,points/NORMAL_PT)
    def fit(first,stop,points):
        nonlocal voices
        batch=cells[first:stop]
        voices=original
        if points!=NORMAL_PT:
            voices=list(original)
            for k,j in batch:
                for start in form['blocks'][k]['starts']:
                    voices[start+j]=scaled(start+j,points)
        row=try_row(batch)
        if row is None:
            for split in range(1,len(batch)):
                row=try_row(batch,(split,))
                if row is not None:break
        return (row,voices) if row is not None else None
    return [row for _,_,row in fit_lyric_rows(len(cells),fit)]


def row_svg(block,begin,end,form,bars,voices,carries,capos,charts,inset,offsets,columns,used_width,staff_width,signs,part):
    starts=block['starts'];main=starts[0];measures=form['measures']
    windows=form.get('_grip_windows')
    if windows is None:
        windows=grip_windows(form,bars,{'configuration':{'capo_fret':capos[0]}})
    ns=[bars[main+i] for i in range(begin,end)]
    durations=[b['end_tick']-b['start_tick'] for b in ns]
    placed,scale,right,chart_height=charts
    layers=[]
    for visit,start in enumerate(starts):
        contents=[voices[start+i] for i in range(begin,end)]
        if not any(m.sung for m in contents):continue
        layers.append((visit,start))
    # 同一遍的正文基线在整行内固定。带轻声提示的行整层预留额外高度。
    tops={}
    layer_height=0
    for visit,start in layers:
        if any(v.cues for v in voices[start+begin:start+end]):
            layer_height+=12
        tops[visit]=layer_height
        layer_height+=STAFF_HEIGHT
    elements=[]
    singing={visit:[] for visit,_ in layers}
    label_clearance=form.get('_label_clearance',0) if chart_height else 0
    tab_top=10+chart_height+(6 if chart_height else 0)+label_clearance;gap=STRING_STEP;bottom=tab_top+gap*5
    for i,at,grip,caption,x,lift in placed:
        y=tab_top-44-lift-label_clearance
        elements.append(diagram(grip,x,y,i+1,at,caption))
        elements.append(line(x,tab_top-2,x,tab_top,.65,f'data-grip-beat="{i+1}/{at}"'))
    # 给房号和返回记号留同一条左边带；普通行也从同一条实印竖线起笔。
    offsets=[1.-LEFT,*offsets[1:]]
    xx=LEFT
    for s in range(6):
        elements.append(line(1.,tab_top+s*gap,staff_width-right,tab_top+s*gap,.34,'class="tab-string-line"'))
    for j,b in enumerate(ns):
        index=main+begin+j;m=measures[index];w=durations[j]*scale
        visits=[start+begin+j for start in starts]
        divider=xx+offsets[j]
        moves={tick:round(at,5) for tick,at in columns[j].items() if abs(at-tick*scale)>.001}
        beat_unit=beat_ticks(b['meter'])
        elastic=any(abs(at-tick*scale)>(0. if tick%beat_unit==0 else subdivision_allowance(beat_unit*scale,True))+.001 for tick,at in columns[j].items())
        clock=escape(json.dumps(moves,separators=(',',':')),quote=True)
        elements.append(line(divider,tab_top,divider,bottom,.85,f'data-tab-barline="{index+1}" data-beat-origin="{xx+inset:.6f}" data-columns="{clock}" data-elastic="{int(elastic)}"'))
        numbers=[n+begin+j+1 for n in starts]
        if form.get('shared_original_picking') and bars[0].get('pickup'):
            label='/'.join('弱起' if n==1 else str(n-1) for n in numbers)
        else:
            label='/'.join(map(str,numbers))
        if (index==0 or bars[index-1]['meter']!=b['meter'] or j==0 and begin==0):
            label+='　'+ '/'.join(map(str,b['meter']))
        if index and capos[index]!=capos[index-1]:
            label+=f'　夹{capos[index]}品'
        tag='data-alt-bar' if block.get('alternate') else 'data-bar'
        plays=','.join(map(str,numbers))
        elements.append(txt(divider+1,tab_top-1,label,LABEL_FONT,'start',attrs=f'fill="#59655f" {tag}="{index+1}" data-plays="{plays}"'))
        if index == 0 and form.get('_opening_no_chord'):
            elements.append(txt((divider+xx+w+offsets[j+1])/2,8,'N.C.',LABEL_FONT,'middle',
                                attrs='data-opening-no-chord="true"'))
        if index in form.get('full_bar_rests',()):
            mid=(divider+xx+w+offsets[j+1])/2
            elements.append(f'<rect x="{mid-3.8:.2f}" y="{tab_top+2*gap:.2f}" width="7.6" height="2.8" data-full-rest="{index+1}"/>')
        attacks=defaultdict(list)
        for note in m['notes']:attacks[note['at']].append(note)
        # 各小节写出实际拨弦，长段的反复由房号和跳转单独表示。
        for string,until in carries[index]:
            yy=tab_top+(string-1)*gap-1.3
            elements.append(line(xx+.8,yy,min(xx+w-1,xx+until*scale),yy,.7))
        rhythms=[]
        at_x={}
        endpoints={}
        connected=set()
        links=m.get('techniques', ())
        sources=form.get('_technique_sources', {}).get(index,links)
        links=[{**source,**relative} for source,relative in zip(sources,links,strict=True)]
        for t in links:
            connected.add((t['at'], t['string']))
            endpoints[t['at'], t['string']]=t['from_note_id']
            endpoints[t['target_at'], t['string']]=t['to_note_id']
        gestures={a['at']:a for a in m.get('actions',[])}
        ticks = sorted(set(attacks)|set(gestures))
        origin = beat_origin(0, durations[j], beat_unit, b.get('pickup'))
        explicit = form.get('_print_durations', {}).get(index, {})
        for k, at in enumerate(ticks):
            notes=attacks.get(at,[])
            gesture=gestures.get(at)
            x=xx+columns[j].get(at,at*scale)+inset
            at_x[at]=x
            if gesture and not notes:
                sign={'stop':'止','hold':'延','air':'空'}[gesture['kind']]
                elements.append(txt(x,tab_top-5,sign,5,attrs=f'data-silent-action="{index+1}/{at}/{gesture["kind"]}"'))
                if gesture['kind'] in ('stop','air'):
                    elements.append(line(x,tab_top-1,x,bottom+1,.35,'stroke-dasharray="1 1.3" opacity=".55"'))
                stop = ticks[k+1] if k+1 < len(ticks) else durations[j]
                length = attack_length(at,0,stop,origin,beat_unit,{at:gesture['action_span_ticks']})
                elements.append(line(x,bottom+1,x,bottom+7,.48,
                                     f'data-rhythm-tick="{b["start_tick"]+at}" data-rhythm-duration="{length}"'))
                rhythms.append((at,length,rhythm_symbol(length)[0],('silent',at)))
                continue
            sweep=gesture and gesture['kind']=='strum'
            if gesture and gesture['kind']=='pinch':
                elements.append(txt(x,tab_top-5,'合',5,attrs='data-pinch="true"'))
            if sweep:
                strings=gesture['strings']
                tail=tab_top+(strings[0]-1)*gap
                tip=tab_top+(strings[-1]-1)*gap
                back=tip+(2.5 if tip<tail else -2.5)
                sweep_id=f'{index+1}/{at}'
                elements.append(f'<g data-default-sweep="{sweep_id}" data-direction="{gesture["direction"]}">'+
                                line(x,tail,x,tip,.8)+f'<polyline points="{x-1.6},{back} {x},{tip} {x+1.6},{back}" stroke="currentColor" stroke-width=".8" fill="none"/></g>')
            for note in notes:
                y=tab_top+(note['string']-1)*gap
                attrs=f'data-tab="{index+1}/{at}/{note["string"]}/{note["fret"]}/{note["length"]}" style="paint-order:stroke;stroke:white;stroke-width:1.4px"'
                if sweep:
                    elements.append(f'<g data-tab="{index+1}/{at}/{note["string"]}/{note["fret"]}/{note["length"]}" data-swept-string="{note["string"]}"/>')
                else:
                    mark=performance_tab_mark(windows,visits,at,note['string'],note['fret'])
                    if (at,note['string']) in endpoints:
                        mark=str(note['fret'])
                        attrs+=f' data-technique-note-id="{escape(endpoints[at,note["string"]],quote=True)}"'
                    elements.append(txt(x,y+2.5,mark,FRET_FONT,bold=True,attrs=attrs))
            # 一组同时拨响的音只画一根节奏杆。不同长度的声部在各自弦上标延音。
            stop = ticks[k+1] if k+1 < len(ticks) else durations[j]
            length = attack_length(at, min(n['length'] for n in notes), stop, origin, beat_unit,
                                   {at:gesture['action_span_ticks']} if gesture else explicit)
            lowest=tab_top+(max(n['string'] for n in notes)-1)*gap
            elements.append(line(x,lowest+3,x,bottom+7,.48,
                                 f'data-rhythm-tick="{b["start_tick"]+at}" data-rhythm-duration="{length}"'))
            flags,dots=rhythm_symbol(length)
            # 附点放在第六弦品号下方、第一道横梁上方，避免与密集拨弦的 × 相碰。
            for dot in range(dots):elements.append(txt(x+2.4+dot*1.7,bottom+6,'·',6))
            rhythms.append((at, length, flags, (at-origin)//beat_unit))
            if not sweep:
                for n in notes:
                    if (at,n['string']) not in connected and (n['length']>length or n['length']>480):
                        y=tab_top+(n['string']-1)*gap-1.3
                        stop_tick=at+n['length']
                        stop=min(xx+w-1,xx+inset+columns[j].get(stop_tick,stop_tick*scale)-2)
                        if stop>x+4:elements.append(line(x+3.5,y,stop,y,.65))
        for t in links:
            group=technique_group(t,at_x[t['at']],at_x[t['target_at']],tab_top+(t['string']-1)*gap,
                                  performance=True)
            elements.append(ET.tostring(group,encoding='unicode'))
        for a,z in form.get('_strum_spans',{}).get(index,()):
            left = xx+inset+columns[j].get(a,a*scale)+1
            right = min(xx+w-1,xx+inset+columns[j].get(z,z*scale)-1)
            y = tab_top-1.7
            if right > left:
                elements.append(f'<path class="right-hand-sustain-group" data-sustain-start="{a+b["start_tick"]}" data-sustain-end="{z+b["start_tick"]}" d="M {left} {y} Q {(left+right)/2} {y+2} {right} {y}" stroke="currentColor" fill="none" stroke-width=".5"/>')
        for level, at, other in beam_segments(rhythms):
            y = bottom + 7 - 1.8*level
            elements.append(line(at_x[at], y, at_x[other] if other is not None else at_x[at]+2.5,
                                 y, 1 if other is not None else .8,
                                 f'data-beam-level="{level}" data-beam-from="{b["start_tick"]+at}" '
                                 f'data-beam-to="{b["start_tick"]+other if other is not None else ""}"'))
        for visit,start in layers:
            native=voices[start+begin+j]
            y=bottom+13+tops[visit]-45*VOICE_SCALE
            base=y+118*VOICE_SCALE
            if j==0 and len(starts)>1:
                singing[visit].append(txt(LEFT-3,base,str(pass_number(block,visit))+'遍',7,'end'))
            singing[visit].append(line(divider,base-12,divider,base+12,.85))
            singing[visit].append(native.draw(xx+inset,y,scale,start+begin+j+1,inset-offsets[j],w+offsets[j+1]-offsets[j],columns[j],index+1))
        xx+=w
    xx+=offsets[-1]+staff_width-used_width
    elements.append(line(xx,tab_top,xx,bottom,.85,'data-tab-barline="end"'))
    marks=not block.get('alternate') and signs.draw(part,begin==0,end==block['length'],LEFT,xx,tab_top)
    if marks:elements.append('<g class="navigation">'+marks+'</g>')
    for visit,_ in layers:
        y=bottom+13+tops[visit]+(118-45)*VOICE_SCALE
        singing[visit].append(line(xx,y-12,xx,y+12,.85))
        elements.append('<g class="singing-pass">'+''.join(singing[visit])+'</g>')
    height=bottom+12+layer_height
    return f'<svg class="score-staff" xmlns="http://www.w3.org/2000/svg" preserveAspectRatio="none" viewBox="0 0 {staff_width:.6f} {height:g}" data-tick-scale="{scale:.10f}" style="width:100%;display:block" fill="{INK}">'+''.join(elements)+'</svg>'


def performance_attack_durations(guitar, form, bars):
    """Bind the updated arrangement to the attacks actually printed in this edition."""
    durations = verified_attack_durations(guitar)
    source_strings = defaultdict(list)
    for n in guitar.get('notes', []):
        if n['start_tick'] in durations:
            source_strings[n['start_tick']].append((int(n['string']), n['fret']))
    print_durations = defaultdict(dict)
    for i, (m, bar) in enumerate(zip(form['measures'], bars)):
        for at, ns in groupby(sorted(m['notes'], key=lambda n: n['at']), key=lambda n: n['at']):
            tick = bar['start_tick'] + at
            if tick in durations and sorted((int(n['string']), n['fret']) for n in ns) == sorted(source_strings[tick]):
                print_durations[i][at] = durations[tick]
    return print_durations


def content(project,form,bars,tempo,vs,staff_width,capos):
    from guitar_print_guides import opening_no_chord

    voice=project['accepted_vocal_project']
    carries=[[] for b in bars]
    from guitar_pattern_performance import strum_sustain_spans
    spans = strum_sustain_spans(project['arrangements']['guitar'],bars[0]['start_tick'],bars[-1]['end_tick'])
    grouped = defaultdict(list)
    for i,m in enumerate(form['measures']):
        a,z = bars[i]['start_tick'],bars[i]['end_tick']
        grouped[i] = [(max(a,s['start_tick'])-a,min(z,s['end_tick'])-a) for s in spans
                      if s['start_tick']<z and a<s['end_tick']]
        sweeps = {e['at'] for e in m.get('actions',()) if e['kind']=='strum'}
        for n in m['notes']:
            if n['at'] in sweeps:
                continue
            stop=bars[i]['start_tick']+n['at']+n['length']
            j=i+1
            while j<len(bars) and bars[j]['start_tick']<stop:
                carries[j].append((n['string'],stop-bars[j]['start_tick']))
                j+=1
    rests=[i for i,m in enumerate(form['measures'])
           if not m['grips'] and not m['notes'] and not carries[i] and not vs[i].sung
           and bars[i]['end_tick']-bars[i]['start_tick']==bars[i]['meter'][0]*1920/bars[i]['meter'][1]]
    form={**form,'full_bar_rests':rests,'_strum_spans':grouped,'_print_durations':performance_attack_durations(project['arrangements']['guitar'], form, bars),
          '_opening_no_chord':opening_no_chord(project)}
    title=voice['title'].partition(' - ')[-1];capo=project['arrangements']['guitar']['configuration']['capo_fret']
    key=voice['notation']['key']['jianpu_one']
    route=ReadingRoute(form,project['shared_analysis'].get('sections',[]),bars,confirmed_form(project))
    items=[];block_rows=[]
    changes=grip_changes(form,bars,form['_grip_windows'])
    intro=f'<h1>{escape(title)}</h1><div class="meta">变调夹 {capo} 品　·　简谱 1={escape(key)}　·　{escape(tempo)}　·　× 照手型拨弦，数字照品数弹，斜线两点照上一小节再弹一遍</div>'
    if form.get('write_repeated_bars'):
        intro=intro.replace('，斜线两点照上一小节再弹一遍','')
    signs=StaffSigns(route)
    plans=four_bar_rows(route.order,form,bars,vs,changes,staff_width,signs)
    for number,(parts,vs) in enumerate(plans):
        charts=[row_charts(form['blocks'][ix],a,z,form,bars,changes,inset,tail,w,columns)
                for ix,a,(z,inset,tail,_,columns,w) in parts]
        height=max(chart[-1] for chart in charts)
        widths=[fit[-1]+(signs.padding(ix) if fit[0]==form['blocks'][ix]['length'] else 0) for ix,_,fit in parts]
        tracks=' '.join(f'{w/staff_width*100:.8f}%' for w in widths)
        cells=[];intervals=[]
        for col,((ix,a,(z,inset,tail,offsets,columns,w)),chart) in enumerate(zip(parts,charts),1):
            block=form['blocks'][ix]
            anchor=f' id="part-{ix}" data-block="{ix}"' if a==0 else ''
            starts=block['starts']
            # 每行实际拨弦和按法都相同时只印一条吉他谱。出现差别才分别列出各遍。
            variants=form.get('shared_original_picking') and any(
                form['measures'][other+j]!=form['measures'][starts[0]+j] or carries[other+j]!=carries[starts[0]+j]
                for other in starts[1:] for j in range(a,z))
            if variants and form.get('shared_original_picking')==2:
                raise ValueError('共用段的和弦、拨弦或延音与第一遍不同')
            staffs=[]
            if form.get('shared_original_picking')==1 and len(parts)>1 and len(starts)>1 and not variants:
                staffs.append('<div class="take">两遍共用</div>' if len(starts)==2 else '<div class="take">各遍共用</div>')
            for visit,start in enumerate(starts if variants else starts[:1]):
                part=block
                placed=(*chart[:3],height)
                if variants:
                    part={**block,'starts':[start],'alternate':visit>0}
                    placed=row_charts(part,a,z,form,bars,changes,inset,tail,w,columns)
                    staffs.append('<div class="take">第'+str(pass_number(block,visit))+'遍</div>')
                svg=row_svg(part,a,z,form,bars,vs,carries,capos,placed,inset,offsets,columns,w,widths[col-1],signs,ix)
                staffs.append(svg)
            cells.append(f'<div style="grid-area:1/{col}"{anchor}>'+''.join(staffs)+'</div>')
            intervals.append([ix,a,z])
        layers=max((sum(any(vs[start+j].sung for j in range(a,fit[0])) for start in form['blocks'][ix]['starts'])
                    for ix,a,fit in parts),default=0)
        grid=f'<div class="staffrow" style="min-height:{system_height_mm(layers):g}mm;grid-template-columns:{tracks};column-gap:{4/staff_width*100:.8f}%">'
        items.append('<section class="unit">'+(intro if number==0 else '')+grid+''.join(cells)+'</div></section>')
        block_rows.append(intervals)
    return items,block_rows,route.names,route.exits


def html_document(project,form,bars,width,tempo,native=None):
    voices=[VocalMeasure(s) for s in (native if native is not None else original_layers(project,bars))]
    width=210. if width is None else width
    height=297.
    guitar=project['arrangements']['guitar']
    if guitar.get('instrumental_techniques') and '_technique_sources' not in form:
        from guitar_tab_marks import performance_print_view
        form=performance_print_view(form,bars,guitar)
    shared=project['shared_analysis']
    harmony=guitar.get('readable_harmony') or shared.get('arranged_harmony') or shared.get('harmony', [])
    capos=[capo_at(guitar,b['start_tick']) for b in bars]
    form={**four_bar_form(form,bars,capos),'align_staff_ends':True}
    form['_grip_windows']=grip_windows(form,bars,guitar,harmony)
    items,rows,titles,exits=content(project,form,bars,tempo,voices,WIDTH*(width-2*SIDE_MM)/REFERENCE_MM,capos)
    title=project['accepted_vocal_project']['title'].partition(' - ')[-1]
    css=f'''@page{{size:{width}mm {height}mm;margin:0}} *{{box-sizing:border-box}}body{{margin:0;color:#192321;font:10pt "Microsoft YaHei",sans-serif}}
.sheet{{width:{width}mm;height:{height-.2}mm;padding:{TOP_MM:g}mm {SIDE_MM:g}mm {BOTTOM_MM:g}mm;break-after:page;display:flex;flex-direction:column}}.sheet:last-child{{break-after:auto}}
main{{flex:1;min-height:0}} footer{{text-align:right;height:4mm;flex:none;font-size:7.5pt;color:#53605a}}h1{{font-size:19pt;margin:0 0 2mm}}
.meta,.route{{font-size:9pt}}.route{{margin:2mm 0 3mm;font-weight:bold}}header{{display:flex;justify-content:space-between;align-items:center;padding:1mm 0;border-top:1.1pt solid #52685e;font-size:10pt}}header small,.exit{{font-size:8pt}}.exit a{{color:inherit;text-decoration:none}}.exit span{{display:inline-block}} .exit{{text-align:right;margin:0 .8mm .4mm}}.exit i{{font-style:normal}}.volta{{display:inline-block;min-width:9mm;border-top:1pt solid;border-left:1pt solid;padding-left:1mm;margin-right:2mm}}.unit{{break-inside:avoid;margin-bottom:.5mm}}svg text{{font-family:"Microsoft YaHei",sans-serif}}.grips{{display:flex;gap:1mm}}.grip{{width:6.7%;height:auto}}'''
    # Use unhinted SVG metrics for lyrics, as for notation numerals.
    css+='svg text[data-lyric]{text-rendering:geometricPrecision}'
    css+='.take{font-weight:bold;font-size:8pt;color:#304d41;padding:1mm 0 0 1mm}'
    css+=f'#units{{width:{width-2*SIDE_MM}mm}}'
    css+='.staffrow{display:grid;align-items:start}.staffrow>div{min-width:0}.unit{margin-bottom:.3mm}header{padding:.65mm 0}'
    css+=f'.unit{{margin-bottom:{SYSTEM_GAP_MM:g}mm}}'
    html='<!DOCTYPE html><html lang="zh"><meta charset="utf-8"><title>'+escape(title)+'</title><style>'+css+'</style><body><div id="units">'+''.join(items)+'</div></body></html>'
    return html,rows,titles,exits,form


READ_CHARTS = """() => Array.from(document.querySelectorAll('svg.score-staff')).flatMap(row => {
    const diagrams=[...row.querySelectorAll('g.grip')], edges=[...row.querySelectorAll('[data-tab-barline]')];
    const boxes=diagrams.map(g=>g.getBoundingClientRect()), barLabels=[...row.querySelectorAll('[data-plays]')].map(t=>t.getBoundingClientRect());
    const overlaps=(a,b)=>Math.min(a.right,b.right)>Math.max(a.left,b.left)+.2 && Math.min(a.bottom,b.bottom)>Math.max(a.top,b.top)+.2;
    const tickX=(edge,tick)=>+edge.dataset.beatOrigin+(JSON.parse(edge.dataset.columns)[tick] ?? tick*+row.dataset.tickScale);
    for(const note of row.querySelectorAll('[data-tab]')){
        const [bar,tick]=note.dataset.tab.split('/').map(Number);
        const swept=note.hasAttribute('data-swept-string');
        const x=swept ? +row.querySelector('[data-default-sweep="'+bar+'/'+tick+'"] line').getAttribute('x1') : +note.getAttribute('x');
        if(Math.abs(x-tickX(edges.find(e=>+e.dataset.tabBarline===bar),tick))>.03)
            throw Error('六线谱拨弦没有对准拍位：'+note.dataset.tab);
    }
    return diagrams.map((g,i)=>{
        const [bar,tick]=g.dataset.grip.split('/').map(Number), index=edges.findIndex(l=>l.dataset.tabBarline===String(bar));
        const start=+edges[index].getAttribute('x1'), end=+edges[index+1].getAttribute('x1');
        const shift=g.transform.baseVal.getItem(0).matrix;
        const frets=[...g.querySelectorAll('line:not(.barre)')].filter(l=>l.getAttribute('y1')===l.getAttribute('y2'));
        const step=(+frets.at(-1).getAttribute('y1')- +frets[0].getAttribute('y1'))/(frets.length-1);
        const pos=Number(g.querySelector('.position')?.textContent || 1);
        const fret=y=>pos+Math.floor((+y- +frets[0].getAttribute('y1'))/step);
        const string=x=>6-Math.round((+x-5)/5);
        const strings=[...g.querySelectorAll('[data-string]')].map(e=>e.tagName==='circle' ?
            [string(e.getAttribute('cx')),fret(e.getAttribute('cy'))] : [string(e.getAttribute('x')),e.textContent==='○'?0:-1]);
        const barre=g.querySelector('.barre');
        return {bar,tick,name:g.querySelector('.chord').textContent,visits:g.querySelector('.visits')?.textContent || '',
            strings,barre:barre?[string(barre.getAttribute('x1')),string(barre.getAttribute('x2')),fret(barre.getAttribute('y1'))]:[],
            expected:tickX(edges[index],tick),center:shift.e+17.5,above:shift.f+34<+edges[index].getAttribute('y1'),
            collision:boxes.slice(0,i).concat(barLabels).some(b=>overlaps(boxes[i],b))};
    });
})"""


READ_ROW_GEOMETRY = """() => [...document.querySelectorAll('article.sheet .staffrow')].map(row=>{
    const origin=row.closest('main').getBoundingClientRect().left;
    const staffs=[...row.querySelectorAll('svg.score-staff')];
    const edges=staffs.map(s=>s.querySelector('[data-tab-barline]').getBoundingClientRect());
    const last=staffs.at(-1).querySelector('[data-tab-barline="end"]').getBoundingClientRect();
    const tops=[...row.querySelectorAll('g.grip .chord')].map(e=>e.getBoundingClientRect().top);
    const spread=values=>values.length ? Math.max(...values)-Math.min(...values) : 0;
    return {left:edges[0].left-origin,right:last.left-origin,staff_spread:spread(edges.map(e=>e.top)),
            chord_spread:spread(tops),charts:tops.length,lyric_sizes_pt:[...new Set([...row.querySelectorAll("text[data-lyric]")].map(n=>+(parseFloat(getComputedStyle(n).fontSize)*n.getScreenCTM().d*.75).toFixed(2)))]};
})"""


def verify_charts(form,bars,diagrams,displayed=None):
    """从绘出的弦、品格和横按读回手型，按所有遍次核对它实际标出的换手点。"""
    actual={}
    for d in diagrams:
        i=d['bar']-1
        x=d['expected']
        if d['collision'] or not d['above'] or abs(x-d['center'])>.04:
            raise ValueError(f'第{i+1}小节手型图被遮挡或没有对准换手拍')
        key=(i,d['tick'])
        if key in actual:raise ValueError('同一拍重复标图')
        actual[key]=d
    wanted=set()
    changes=grip_changes(form,bars,form['_grip_windows'])
    for step in form['route']:
        block=form['blocks'][step['block']];visit=step['visit']
        for offset in range(block['length']):
            i=block['starts'][visit]+offset
            for h in form['measures'][i]['grips']:
                printed=displayed[i+1]-1 if displayed else block['starts'][0]+offset
                key=printed,h['at']
                d=actual.get(key);g=h['grip']
                shown=d is not None and (not d['visits'] or str(pass_number(block,visit)) in re.findall(r'\d+',d['visits']))
                if shown!=(h['at'] in changes[i]):raise ValueError(f'第{i+1}小节实际换手与印图不符')
                if shown:
                    wanted.add(key)
                    defined={int(s):f for s,f in g['frets'].items()}
                    frets={s:defined.get(s,-1) for s in range(1,7)}
                    if d['name']!=g['name'] or dict(d['strings'])!=frets or d['barre']!=list(g.get('barre') or ()):
                        raise ValueError(f'第{i+1}小节印出的手型与拨弦不符')
    if set(actual)!=wanted:raise ValueError('谱上多出与演奏无关的手型')


LAYOUT_SCRIPT = """async () => {
            const units=[...document.querySelectorAll('.unit')]; let sheet,main;
            // 同一行中的倚音、弧线与歌词各占不同的拍位。只在左右相遇的地方留出上下净距。
            for(const row of document.querySelectorAll('svg.score-staff')){
                const rect=row.getBoundingClientRect(), scale=rect.width/row.viewBox.baseVal.width;
                function bounds(el){
                    const r=el.getBoundingClientRect();
                    const stroke=(parseFloat(el.getAttribute('stroke-width'))||0)*el.getScreenCTM().a/scale/2;
                    return {el,left:(r.left-rect.left)/scale-stroke,right:(r.right-rect.left)/scale+stroke,
                        top:(r.top-rect.top)/scale-stroke,bottom:(r.bottom-rect.top)/scale+stroke};
                }
                const near=(a,b)=>a.left<b.right+1.5 && b.left<a.right+1.5;
                const occupied=[...row.children].filter(e=>!e.classList.contains('singing-pass') && !e.classList.contains('navigation')).map(bounds);
                occupied.push(...[...row.querySelectorAll('.navigation text,.navigation path,.navigation circle,.navigation rect')].map(bounds));
                let lastBase=+row.querySelector('[data-tab-barline="end"]').getAttribute('y2');
                for(const pass of row.querySelectorAll('.singing-pass')){
                    // 保留弧形。只把整条位于音符上方的弧线与倚音一起下移。
                    for(const arc of pass.querySelectorAll('.native-voice path')){
                        const box=arc.getBBox();
                        if(box.y+box.height<100)arc.setAttribute('transform','translate(0 14)');
                    }
                    const marks=[...pass.querySelectorAll('text,line,circle,path,rect,ellipse')].map(bounds);
                    const lyrics=marks.filter(m=>m.el.hasAttribute('data-lyric-band'));
                    const notation=marks.filter(m=>!m.el.hasAttribute('data-lyric-band'));
                    let lift=5;
                    for(const word of lyrics)for(const mark of notation){
                        if(near(word,mark) && mark.top<word.bottom)lift=Math.min(lift,word.top-mark.bottom-1.5);
                    }
                    if(lift>0)for(const word of lyrics){
                        const dy=lift*scale/word.el.getScreenCTM().a;
                        for(const attr of (word.el.tagName==='text'?['y']:['y1','y2']))
                            word.el.setAttribute(attr,+word.el.getAttribute(attr)-dy);
                        word.top-=lift;word.bottom-=lift;
                    }
                    const divider=pass.querySelector(':scope > line');
                    const base=(+divider.getAttribute('y1') + +divider.getAttribute('y2'))/2;
                    let shift=lastBase+(pass.previousElementSibling?.classList.contains('singing-pass')?VOICE_STEP_UNITS:FIRST_VOICE_UNITS)-base;
                    for(const mark of marks)for(const above of occupied)
                        if(near(mark,above))shift=Math.max(shift,above.bottom+2.8-mark.top);
                    pass.setAttribute('transform','translate(0 '+shift+')');
                    for(const mark of marks){mark.top+=shift;mark.bottom+=shift;occupied.push(mark);}
                    lastBase=base+shift;
                }
                row.viewBox.baseVal.height=Math.max(...occupied.map(m=>m.bottom))+2.8;
            }
            function add(){sheet=document.createElement('article');sheet.className='sheet';main=document.createElement('main');
                const footer=document.createElement('footer');sheet.append(main,footer);document.body.append(sheet);}
            add();
            // 下一整行还能放进正文时继续放入本页，页脚始终留在页面底部。
            main.append(...units);
            const capacity=main.getBoundingClientRect().height-.5;
            const heights=units.map(u=>u.getBoundingClientRect().height);
            const grids=units.map(u=>u.querySelector('.staffrow'));
            const empty=grids.map(g=>{
                if(!g)return 0;
                const old=g.style.minHeight,h=g.getBoundingClientRect().height;
                g.style.minHeight='0';
                const blank=Math.max(0,h-g.getBoundingClientRect().height);
                g.style.minHeight=old;
                return blank;
            });
            const plans=await window.planPrintedPages(heights,capacity,capacity,empty);
            let at=0;
            const pages=[];
            for(const [count,gap,trim] of plans){
                if(at)add();
                pages.push(sheet);
                main.style.display='flex';main.style.flexDirection='column';main.style.rowGap=gap+'px';
                for(let j=at;j<at+count;j++){
                    const u=units[j],g=grids[j];
                    if(trim&&empty[j])g.style.minHeight=(g.getBoundingClientRect().height-trim*empty[j])+'px';
                    u.style.marginBottom='0';u.style.flex='none';main.append(u);
                }
                at+=count;
            }
            document.querySelector('#units').remove();
            pages.forEach((s,i)=>{
                s.lastChild.textContent=(i+1)+' / '+pages.length;
            });
            const loc={};pages.forEach((s,i)=>s.querySelectorAll('[data-block]').forEach(h=>loc[h.dataset.block]=i+1));
            const numbers=t=>(t?.match(/[0-9]+/g)||[]).map(Number);
            const endings=[...document.querySelectorAll('.volta-start')].map(g=>[+g.closest('[data-block]').dataset.block,numbers(g.textContent)]);
            const landmarks=[...document.querySelectorAll('[data-landmark]')].map(g=>({kind:g.dataset.landmark,number:+g.dataset.number,part:+g.dataset.part}));
            const jumps=[...document.querySelectorAll('[data-jump]')].map(g=>{
                const label=g.querySelector('text')?.textContent || '', href=g.getAttribute('href');
                if(href && !document.getElementById(href.slice(1)))throw Error('反复记号目标不存在');
                return {kind:g.dataset.jump,number:+g.dataset.number,part:+g.dataset.part,visits:/^[0-9,]+[.]$/.test(label)?numbers(label):[],target:href?Number(href.slice(6)):null};
            });
            return {pages:pages.length,overflow:pages.some(s=>s.firstChild.lastChild.getBoundingClientRect().bottom>s.firstChild.getBoundingClientRect().bottom+.5),
                bars:[...document.querySelectorAll('[data-bar]')].map(n=>+n.dataset.bar),
                sectionPages:loc,sectionOrder:[...document.querySelectorAll('[data-block]')].map(h=>+h.dataset.block),
                printedVisits:[...document.querySelectorAll('[data-plays]')].map(n=>[+(n.dataset.bar||n.dataset.altBar),n.dataset.plays.split(',').map(Number)]),
                barCounts:units.map(u=>u.querySelectorAll('[data-bar]').length),
                repeat:[...document.querySelectorAll('[data-repeat-bar]')].map(n=>+n.dataset.repeatBar),
                tabs:[...document.querySelectorAll('[data-tab]')].map(n=>[n.dataset.tab,n.textContent]),
                endings,landmarks,jumps,
                cues:[...document.querySelectorAll('[data-unpitched-last]')].map(
                    n=>[+n.dataset.unpitchedLyric,+n.dataset.unpitchedLast,n.textContent]),
                lyrics:[...document.querySelectorAll('[data-lyric]')].map(n=>+n.dataset.lyric),counts:pages.map(s=>s.querySelectorAll('.unit').length)};
        }"""


def verify_tab_marks(tabs, form, displayed):
    visits = defaultdict(list)
    for visit, printed in displayed.items():
        visits[printed].append(visit-1)
    sweeps = {num: {a['at']: a['strings'] for a in form['measures'][num-1].get('actions', [])
                    if a['kind']=='strum'} for num in visits}
    actual = defaultdict(list)
    for raw, mark in tabs:
        num, at, string, fret, length = map(int, raw.split('/'))
        strings = sweeps[num].get(at)
        if strings is not None:
            if mark != '' or string not in strings:
                raise ValueError('扫弦箭头的弦组与发声音不符')
        else:
            expected = performance_tab_mark(form['_grip_windows'], visits[num], at, string, fret)
            if mark != expected:
                raise ValueError(f'第{num}小节拍位 {at} 第{string}弦六线谱字形应为 {expected!r}，实印 {mark!r}')
        actual[num].append((at, string, fret, length))
    return actual


def grouped_lyric_indices(voice, printed):
    """A single unpitched cue can display several consecutive characters."""
    cues={c['character_index']:c for c in voice.get('unpitched_lyric_cues',())}
    for first,last,text in printed:
        indices=range(first,last+1)
        if not indices or any(i not in cues for i in indices):
            raise ValueError('轻声提示没有对应的原歌词')
        expected=''.join(cues[i]['text'] for i in indices)+'（'+cues[first].get('label','轻声')+'）'
        if text!=expected:
            raise ValueError(f'轻声提示与原歌词不一致 {first}–{last}')
        yield from indices


def export(project,form,source,output,width,tempo):
    from playwright.sync_api import sync_playwright
    from pypdf import PdfReader
    import pypdfium2 as pdfium
    from .engine import safe_title,sha
    bars=json.loads((source/'guitar/repeat_plan.json').read_bytes())['actual_measure_timeline']
    native=json.loads((source/'performance_voice.json').read_bytes())
    title=safe_title(project['accepted_vocal_project']['title'].partition(' - ')[-1])
    path=output/'吉他弹唱反复谱.html';pdf=output/(title+'_吉他伴奏谱_参考版式.pdf')
    with sync_playwright() as p:
        from playwright.sync_api import Error as BrowserError
        browser=p.chromium.launch(executable_path=CHROME,headless=True)
        page=browser.new_page()
        page.expose_function('planPrintedPages',paginate)
        # 小节号与高弦品数挤在同一处时，给两者留出净高并重新分页。
        # 每次重排都从原始曲式开始，保留首次已能容纳小节号的版面。
        original_form=form
        for clearance in (0,4,8):
            html,rows,titles,exits,form=html_document(project,{**original_form,'_label_clearance':clearance},bars,width,tempo,native)
            path.write_text(html,'utf8')
            page.goto(path.resolve().as_uri());page.emulate_media(media='print');page.evaluate('document.fonts.ready')
            check=page.evaluate(LAYOUT_SCRIPT.replace('VOICE_STEP_UNITS',str(VOICE_STEP_MM*WIDTH/REFERENCE_MM)).replace('FIRST_VOICE_UNITS',str(FIRST_VOICE_MM*WIDTH/REFERENCE_MM)))
            if check['overflow']:raise ValueError('反复谱页面越界。')
            try:
                page.evaluate(PLACE_LABELS)
                break
            except BrowserError as exc:
                if '小节号在六线谱左上角缺少净空' not in str(exc) or clearance==8:
                    raise
        geometry=page.evaluate(READ_ROW_GEOMETRY)
        for i,row in enumerate(geometry):
            if max(abs(row[k]-geometry[0][k]) for k in ('left','right'))>.3:
                raise ValueError(f'第{i+1}行六线谱左右边界未对齐')
            if row['staff_spread']>.3 or row['chord_spread']>.3:
                raise ValueError(f'第{i+1}行的六线谱或和弦图未在同一高度')
        charts=page.evaluate(READ_CHARTS)
        displayed={}
        for printed, visits in check['printedVisits']:
            for visit in visits:
                if visit in displayed:
                    raise ValueError('同一遍同一小节有两条吉他谱')
                displayed[visit]=printed
        if set(displayed)!=set(range(1,len(bars)+1)):
            raise ValueError('吉他谱缺少实演小节')
        for block in form['blocks']:
            for off in range(block['length']):
                family={start+off+1 for start in block['starts']}
                if any(displayed[visit] not in family for visit in family):
                    raise ValueError('谱行的遍次指向了其他乐段')
        verify_charts(form,bars,charts,displayed)
        actual=verify_tab_marks(check['tabs'],form,displayed)
        roots=page.locator('svg.score-staff').evaluate_all(
            'rows => rows.filter(r=>r.querySelector("[data-technique-id]")).map(r=>new XMLSerializer().serializeToString(r))')
        tech=verify_techniques([ET.fromstring(r) for r in roots],project['arrangements']['guitar'],bars,displayed)
        issues=technique_collisions(page)
        from .engine import save
        evidence=output/'evidence'
        evidence.mkdir(exist_ok=True)
        save(evidence/'technique_geometry_check.json',tech)
        save(evidence/'text_collision_check.json',dict(passed=not issues,issues=issues,techniques=tech['marks']))
        if issues:
            raise ValueError(f'技巧字母与其他文字相碰 {issues[:5]}')
        arrows=page.locator('[data-default-sweep]').evaluate_all("""els => els.map(e => {
            const shaft=e.querySelector('line'), head=e.querySelector('polyline').points;
            return [e.dataset.defaultSweep,shaft.y1.baseVal.value,shaft.y2.baseVal.value,head[1].y];
        })""")
        swept={}
        for address,tail,tip,head in arrows:
            bar,at=map(int,address.split('/'))
            if (bar,at) in swept or abs(tip-head)>.02 or abs(tip-tail)<.1:
                raise ValueError('实印扫弦箭头缺失、重复或箭尖与杆身不相接')
            swept[bar,at]=('down' if tail>tip else 'up',abs(tip-tail))
        required={}
        for visit in set(displayed.values()):
            for a in form['measures'][visit-1].get('actions',[]):
                if a['kind']=='strum':
                    required[visit,a['at']]=(a['direction'],abs(a['strings'][0]-a['strings'][-1])*STRING_STEP)
        if required.keys()!=swept.keys() or any(required[k][0]!=swept[k][0] or abs(required[k][1]-swept[k][1])>.03 for k in required):
            raise ValueError('实印扫弦箭头与选定方向或经过的弦不符')
        voice_marks=verify_voice(native,page.evaluate(READ_VOICE),bars,form)
        from guitar_rhythm_beams import verify_action_rhythm
        lines = page.locator('line[data-rhythm-tick],line[data-beam-from]').evaluate_all(
            'els => els.map(e=>Object.fromEntries([...e.attributes].map(a=>[a.name,a.value])))')
        checked_rhythm = verify_action_rhythm(lines,bars,project['arrangements']['guitar'])
        path.write_text(page.content(),'utf8')
        from score_follow_capture import capture
        capture(page, output, 'guitar')
        page.pdf(path=str(pdf),prefer_css_page_size=True,print_background=True);browser.close()
    check['lyrics'].extend(grouped_lyric_indices(project['accepted_vocal_project'],check['cues']))
    wanted={c['index'] for c in project['accepted_vocal_project']['lyrics']['characters'] if c.get('start_seconds') is not None
            and c.get('human_review',{}).get('status')!='user_confirmed_elided'}
    if wanted-set(check['lyrics']):raise ValueError('反复谱漏印歌词编号 '+str(sorted(wanted-set(check['lyrics']))))
    steps=read_signs(check['sectionOrder'],dict(check['endings']),check['landmarks'],check['jumps'],len(form['route']))
    if steps!=[(s['block'],s['visit']) for s in form['route']]:raise ValueError('实印的反复记号与演奏顺序不符')
    chronological=[]
    for current,visit in steps:
        block=form['blocks'][current]
        chronological.extend(range(block['starts'][visit],block['starts'][visit]+block['length']))
    if chronological!=list(range(len(bars))):
        raise ValueError('按谱尾实印的房子及跳转次序弹奏，有小节重复或遗漏')
    printed=[form['blocks'][k]['starts'][0]+i+1 for row in rows for k,a,z in row for i in range(a,z)]
    if check['bars']!=printed or check['barCounts']!=[sum(z-a for k,a,z in row) for row in rows]:
        raise ValueError('实际印出的小节号或每行小节数与排版计划不符')
    for block in form['blocks']:
        for offset in range(block['length']):
            num=block['starts'][0]+offset+1
            if num in check['repeat']:actual[num]=actual[num-1]
            for start in block['starts']:
                needed=[(n['at'],n['string'],n['fret'],n['length']) for n in form['measures'][start+offset]['notes']]
                if Counter(actual[displayed[start+offset+1]])!=Counter(needed):raise ValueError(f'第{start+offset+1}小节的印刷拨法和演奏数据不一致')
    reader=PdfReader(pdf);texts=[p.extract_text() or '' for p in reader.pages]
    if len(texts)!=check['pages'] or any(not t.strip() for t in texts):raise ValueError('反复谱页数不符')
    pages={int(k):v for k,v in check['sectionPages'].items()}
    pdf_destinations={str(k).lstrip('/'):reader.get_destination_page_number(dest)+1
                      for k,dest in reader.named_destinations.items()}
    for i in {j['target'] for j in check['jumps'] if j['target'] is not None}:
        if pdf_destinations.get(f'part-{i}')!=pages[i]:
            raise ValueError(f'PDF 中跳到“{titles[i]}”的链接与纸上页码不符')
    if ''.join(tempo.split()) not in ''.join(texts[0].split()):raise ValueError('反复谱参考速度错误')
    images=output/'JPG';images.mkdir();archive=output/(title+'_吉他伴奏谱_参考版式_JPG.zip')
    document=pdfium.PdfDocument(str(pdf))
    try:
        with zipfile.ZipFile(archive,'w') as z:
            for i in range(len(document)):
                pg=document[i];bm=pg.render(scale=300/72);dest=images/(title+f'_吉他伴奏谱_{i+1:02}.jpg')
                bm.to_pil().convert('RGB').save(dest,quality=95,dpi=(300,300));bm.close();pg.close();z.write(dest,dest.name)
    finally:document.close()
    with zipfile.ZipFile(archive) as z:
        if z.testzip() is not None:raise ValueError('反复谱逐页图片校验失败')
    report=dict(passed=True,pages=len(texts),layout_id='guitar-performing-form-v1',rows=len(rows),
                performance_project=str(source/'project.json'),
                printed_measures=sum(b['length'] for b in form['blocks']),source_full_measures=len(bars),
                bars_per_row=check['barCounts'],row_geometry=geometry,blocks=form['blocks'],route=form['route'],
                section_titles=titles,section_pages=pages,printed_section_order=check['sectionOrder'],
                variant_bars_printed=sum(1 for number,visits in check['printedVisits'] if number not in printed),
                transitions=dict(exits),printed_signs={k:check[k] for k in ('endings','landmarks','jumps')},source_sha256=sha(source/'project.json'),
                output_pdf=pdf.name,jpg_zip=archive.name,printed_lyric_indices=len(set(check['lyrics'])),
                original_voice=voice_marks,inline_diagrams=len(charts),conditional_diagrams=sum(bool(d['visits']) for d in charts),
                strums=dict(arrows=len(arrows),rhythm=checked_rhythm),techniques=tech,
                route_expanded_from_paper=len(chronological),tab_notes_expanded=sum(len(m['notes']) for m in form['measures']),
                tab_attack_glyphs_checked=sum(bool(mark) for _,mark in check['tabs']))
    (output/'verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),'utf8')
    (output/'index.html').write_text('<meta charset="utf-8"><a href="'+escape(pdf.name)+'">打开吉他弹唱反复谱</a>','utf8')
    return report

