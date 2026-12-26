"""Versioned, independently replaceable score parts."""
from collections import Counter
from hashlib import sha256
import unicodedata

from score_follow_clock import audio_seconds


def song_id(title):
    return sha256(unicodedata.normalize('NFC', title.strip()).encode('utf8')).hexdigest()[:16]


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def timeline(source, part):
    if part != 'vocal':
        return source.bars
    voice = source.project['accepted_vocal_project']
    bars = voice['timing'].get('measure_timeline')
    if bars:
        return bars
    length = voice['statistics']['bar_ticks']
    return [dict(start_tick=t,end_tick=min(t+length,source.clock.total_ticks))
            for t in range(0,source.clock.total_ticks,length)]


def _label(rows, start, stop):
    return ' / '.join(dict.fromkeys(e['label'] for e in rows
                                    if e['start_tick'] < stop and e['end_tick'] > start))


def _band(rect, hits):
    return [rect[0],min([rect[1]]+[h[2] for h in hits]),
            rect[2],max([rect[3]]+[h[3] for h in hits])]


def _piano_cursor(hits, length, left, right):
    """Maximize distinct real columns, breaking ties in favor of the right hand.

    An engraved vocal onset can share a column with a different piano tick.
    Only cursor motion is interpolated. Every head stays at its own hit position.
    """
    priority = {'right':3, 'vocal':2, 'left':1}
    columns = sorted({(t,x,priority[k]) for t,x,_,_,k in hits
                      if k in priority and 0<t<length})
    paths = [([(0,left)],0)]
    def rank(path):
        return len(path[0]),path[1]
    for t,x,weight in columns:
        if left<x<right:
            points,total = max((p for p in paths if p[0][-1][0]<t and p[0][-1][1]<x),key=rank)
            paths.append((points+[(t,x)],total+weight))
    chosen = max(paths,key=rank)[0]+[(length,right)]
    points = dict(chosen)
    shared = sorted({t for t,_,_ in columns}-points.keys())
    for t in shared:
        (a,x),(b,y) = next((p,q) for p,q in zip(chosen,chosen[1:]) if p[0]<t<q[0])
        points[t] = x+(y-x)*(t-a)/(b-a)
    return [[t,x] for t,x in sorted(points.items())],shared


def _visit(source, part, row, bar, play, bars):
    n = bar['number']
    actual = bars[play-1]
    a,b = actual['start_tick'],actual['end_tick']
    length = b-a
    require((bar.get('start',a),bar.get('end',b)) == (a,b),f'实印小节 {play} 时间不符')
    rect = bar['rect']
    x0,_,x1,_ = rect
    passes = bar['plays']
    index = passes.index(play)+1
    printed = bar.get('printed') or []
    voice = next((v for v in bar.get('voices',[]) if v['play']==play), None)
    alt = next((v for v in bar.get('variants',[]) if v['play']==play), None)
    tab = vocal = variant = None
    hits = []
    if part == 'guitar':
        tab = rect
        origin = bars[(play if alt else n)-1]['start_tick']
        if alt:
            require(index == alt['pass'], '变奏遍次不符')
            variant = alt['rect']
        for t,x,y,z,kind in (alt or bar)['hits']:
            if kind in ('stem','tab'):
                t -= origin
                if kind == 'tab':
                    t = max(t,0)
            hits.append([t,x,y,z,kind])
        if voice:
            require(voice['pass'] in (None,index), '人声遍次不符')
            vocal = [x0,voice['rect'][1],x1,voice['rect'][3]]
            hits.extend(voice['hits'])
    else:
        hits = bar['hits']
        if part == 'vocal':
            vocal = _band(rect,hits)
        else:
            staff = bar['staves_y'][0]
            vocal = [x0,staff[0],x1,staff[1]]
    # A zero-tick glyph is inset from the rule. Keep both the rule in
    # anchors and the exact glyph in note_hits. Polyphony shares one cursor.
    points = {0:x0,length:x1}
    for kind in ('right','stem','vocal','left','fret','tab','lyric','chord'):
        for t,x,_,_,k in hits:
            if k == kind and 0 < t < length and x0 < x < x1:
                points.setdefault(t,x)
    anchors = [[0,x0]]
    for t,x in sorted(points.items()):
        if x > anchors[-1][1]:
            anchors.append([t,x])
    if part=='piano':
        anchors,shared = _piano_cursor(hits,length,x0,x1)
    return dict(visit_index=play-1,play_measure=play,display_measure=n,start_tick=a,end_tick=b,
                start_sec=audio_seconds(source.clock,a),end_sec=audio_seconds(source.clock,b),
                page=row['page'],system_id=row['id'],pass_index=index,total_passes=len(passes),
                paper_label=printed[index-1] if len(printed)==len(passes) else str(n),
                tab_bbox=tab,vocal_bbox=vocal,variant_bbox=variant,
                measure_bbox=[x0,row['bbox'][1],x1,row['bbox'][3]],rule_bbox=rect,
                chord_label=_label(source.timing['chords'],a,b),
                section_label=_label(source.timing['sections'],a,b),
                anchors=anchors,note_hits=sorted(hits),
                **({'staves_y':bar['staves_y'],'cursor_interpolated_ticks':shared} if part=='piano' else {}))


def assemble(source, part, pages, raw):
    bars = timeline(source,part)
    systems, visits, zones = [],[],[]
    for page,rows in enumerate(raw,1):
        for row in rows:
            printed = row['bars']
            system = dict(id=len(systems)+1,page=page,bbox=row['bbox'],
                          bar_range=[printed[0]['number'],printed[-1]['number']])
            systems.append(system)
            for bar in printed:
                plays = bar['plays']
                for layer in bar.get('voices',[])+bar.get('variants',[]):
                    require(layer['play'] in plays,'未绑定演奏遍次')
                for play in plays:
                    v = _visit(source,part,system,bar,play,bars)
                    visits.append(v)
                    if part!='guitar':
                        zones.append(dict(page=page,bbox=v['measure_bbox'],kind='measure',plays=[play]))
                    if part=='guitar':
                        if play==plays[0]:
                            zones.append(dict(page=page,bbox=v['tab_bbox'],kind='tab',plays=plays))
                        for key in ('vocal','variant'):
                            if v[key+'_bbox']:
                                zones.append(dict(page=page,bbox=v[key+'_bbox'],kind=key,plays=[play]))
    visits.sort(key=lambda v:v['play_measure'])
    result = dict(schema_version=1,song_id=source.song_id,part=part,
                  pdf_sha256=source.files[part+'_pdf']['sha256'],pages=pages,systems=systems,
                  systems_per_page=list(map(len,raw)),visits=visits,hotspots=zones,clock=source.timing)
    if part=='vocal':
        first = visits[0]['start_sec']
        caption = source.clock.project['timing'].get('listening_intro_caption')
        result.update(first_bar_sec=first,pre_entry_label=caption or ('前奏' if first>0 else ''))
    validate(result,source)
    return result


def hit_test(data,page,x,y,current_pass=1):
    for z in data['hotspots']:
        l,t,r,b = z['bbox']
        if page==z['page'] and l<=x<r and t<=y<b:
            choices = z['plays']
            return choices[current_pass-1 if 1<=current_pass<=len(choices) else 0],choices
    for v in data['visits']:
        l,t,r,b = v['measure_bbox']
        if v['page']==page and l<=x<r and t<=y<b:
            return v['play_measure'],[v['play_measure']]
    return None


def visit_at(data,seconds):
    """Return no measure during pre-roll, unprinted introductions or ring-out."""
    from bisect import bisect_right
    visits = data['visits']
    i = bisect_right(visits,seconds,key=lambda v:v['start_sec'])-1
    if i>=0 and seconds<visits[i]['end_sec']:
        return visits[i]
    return None


def _box(box):
    l,t,r,b = box
    require(0<=l<r<=1 and 0<=t<b<=1,f'坐标越界 {box}')


def validate(data,source):
    part = data['part']
    require(data['schema_version']==1 and part in ('guitar','piano','vocal')
            and data['song_id']==source.song_id,'曲谱身份错误')
    ref = source.files[part+'_pdf']
    require(data['pdf_sha256']==ref['sha256'] and len(data['pages'])==ref['pages'],'PDF 绑定不符')
    bars = timeline(source,part)
    legato_ticks = set()
    if part == 'guitar':
        from score_follow_sources import guitar_legato_ticks

        legato_ticks = guitar_legato_ticks(source)
    systems = {r['id']:r for r in data['systems']}
    counts = Counter(r['page'] for r in systems.values())
    # A vocal print may end with a review-only lyrics page. Verification
    # additionally requires exact PDF pixels for any page without rules.
    require(len(systems)==len(data['systems']) and len(data['systems_per_page'])==len(data['pages'])
            and all(1<=p<=len(data['pages']) for p in counts)
            and (part=='vocal' or len(counts)==len(data['pages']))
            and [counts[i+1] for i in range(len(data['pages']))]==data['systems_per_page'],'每页谱行数不符')
    for row in systems.values():
        _box(row['bbox'])
    require(data['clock']==source.timing and all(m['max_error_ms']<=.1 for m in source.timing['midi'].values()),
            '时钟记录不符')
    visits = data['visits']
    require(len(bars)==len(visits),'小节覆盖率不足')
    groups = {}
    for i,(v,bar) in enumerate(zip(visits,bars)):
        a,b = bar['start_tick'],bar['end_tick']
        require((v['visit_index'],v['play_measure'],v['start_tick'],v['end_tick'])==(i,i+1,a,b)
                and a<b and (not i or visits[i-1]['end_tick']==a),f'演奏顺序不连续 {i+1}')
        require(v['start_sec']==audio_seconds(source.clock,a) and v['end_sec']==audio_seconds(source.clock,b)
                and v['start_sec']<v['end_sec'],'时钟不连续')
        row = systems[v['system_id']]
        require(v['page']==row['page'],'谱行页码不符')
        groups.setdefault((row['id'],v['display_measure']),[]).append(v)
        for name in ('measure_bbox','rule_bbox','tab_bbox','vocal_bbox','variant_bbox'):
            if v[name] is not None:
                _box(v[name])
        anchors = v['anchors']
        l,_,r,_ = v['measure_bbox']
        require(anchors[0]==[0,l] and anchors[-1]==[b-a,r] and
                all(t<u and x<y for (t,x),(u,y) in zip(anchors,anchors[1:])),f'拍位不递增 {i+1}')
        anchor_ticks = {point[0] for point in anchors}
        if legato_ticks:
            tab_ticks = {a+t for t,_,_,_,kind in v['note_hits'] if kind in ('tab', 'fret')}
            require(all(t in tab_ticks and t-a in anchor_ticks for t in legato_ticks if a <= t < b),
                    f'第 {i+1} 小节缺少左手连音的跟谱拍位')
        for t,x,y,z,k in v['note_hits']:
            require(0<=t<b-a and 0<=x<=1 and 0<=y<z<=1 and k,
                    f'第 {i+1} 小节音符越界 {t,x,y,z,k} / {b-a}')
            if k not in ('lyric','chord','grace'):
                require(t in anchor_ticks,f'第 {i+1} 小节缺少音符拍位 {t}')
        if part=='piano':
            staves = v['staves_y']
            require(len(staves)==3 and all(0<=y<z<=1 for y,z in staves)
                    and all(p[1]<q[0] for p,q in zip(staves,staves[1:])),'三谱表越界')
    require({key[0] for key in groups}==systems.keys(),'谱行未覆盖')
    for sid,row in systems.items():
        numbers = [n for key,n in groups if key==sid]
        require([min(numbers),max(numbers)]==row['bar_range'],'谱行小节范围不符')
    for group in groups.values():
        plays = [v['play_measure'] for v in group]
        for i,v in enumerate(group,1):
            require((v['pass_index'],v['total_passes'])==(i,len(group)),'反复路线不完整')
            if part=='guitar':
                for kind in ('tab','vocal','variant'):
                    box = v[kind+'_bbox']
                    if box:
                        l,t,r,b = box
                        require(hit_test(data,v['page'],(l+r)/2,(t+b)/2,i)==
                                (v['play_measure'],plays if kind=='tab' else [v['play_measure']]),'反向热区不符')
