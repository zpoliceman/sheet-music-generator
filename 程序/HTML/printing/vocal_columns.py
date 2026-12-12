"""Measure the sung digits and words before fitting complete measures on a vocal line."""
from measure_row_policy import MINIMUM_NOTE_MM
from bisect import bisect_left
from collections import defaultdict
from .notation import bold_width, text_width


def vocal_columns(scene, compact=False):
    gap=1.8 if compact else 4.
    boxes=list(scene.measure_boxes.values())
    edges={x for box in boxes for x in (box['x'],box['x']+box['width'])}
    heads={g['x'] for box in boxes for beat in box['beats'] for g in beat['glyphs']}
    main={g['x'] for box in boxes for beat in box['beats'] for g in beat['glyphs'] if g.get('part',0)==0}
    attacks={item[1] for item in scene.items if item[0]=='text' and item[2]==118 and item[1] in main and any(c in '1234567' for c in item[3])}
    anchors=sorted(edges|heads)
    bands=defaultdict(dict)
    def nearest(x):
        i=bisect_left(anchors,x)
        return min(anchors[max(0,i-1):i+1],key=lambda t:abs(t-x))
    def take(x,y,left,right):
        col=nearest(x)
        lo,hi=bands[col].get(y,(0.,0.))
        bands[col][y]=(min(lo,x-col+left),max(hi,x-col+right))
    for item in scene.items:
        if item[0]=='text':
            _,x,y,value,size,_,anchor,weight=item
            width=(bold_width if weight=='bold' else text_width)(value,size)
            lo=-{'middle':.5,'end':1.}.get(anchor,0.)*width
            # 倚音只比主音高 12 个绘图单位，两种数字在竖直方向相交。
            # 共用横向留白约束，保留倚音原来的大小、高度和先后次序。
            take(x,118 if y==106 else y,lo,lo+width)
        elif item[0]=='dot':
            _,x,y,r,*_=item
            take(x,118,-r,r)
    positions={};previous={};end=0.;cursor=0.;prev=None
    previous_head = None
    minimum = (MINIMUM_NOTE_MM + .04) * 1350 / 190
    for col in anchors:
        if prev is not None:cursor+=max(.75,min(6.,(col-prev)*.045)) if compact else max(2.,min(13.,(col-prev)*.10))
        if col in edges:
            cursor=max(cursor,end+gap)
            previous={};boundary=cursor
        for y,(lo,hi) in bands[col].items():
            cursor=max(cursor,boundary+gap-lo,previous.get(y,-1e9)+gap-lo)
        if col in attacks:
            if previous_head is not None:
                cursor=max(cursor,previous_head+minimum)
            previous_head=cursor
        positions[col]=cursor
        for y,(lo,hi) in bands[col].items():
            previous[y]=cursor+hi;end=max(end,cursor+hi)
        prev=col
    return positions


def fit_vocal_columns(positions,width,left):
    old=sorted(positions)
    length=positions[old[-1]]-positions[old[0]]
    if length>width+.01:raise ValueError('三个完整人声小节在当前纸宽内放不下')
    factor=(width-length)/(old[-1]-old[0])
    placed={x:left+positions[x]-positions[old[0]]+(x-old[0])*factor for x in old}
    def move(x):
        if x in placed:return placed[x]
        i=bisect_left(old,x)
        if not i:return placed[old[0]]+x-old[0]
        if i==len(old):return placed[old[-1]]+x-old[-1]
        a,b=old[i-1:i+1]
        return placed[a]+(placed[b]-placed[a])*(x-a)/(b-a)
    return move
