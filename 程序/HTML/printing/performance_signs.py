"""把演奏次序写成六线谱上的反复线、跳房子、Segno 和 Coda。"""
from collections import Counter, defaultdict


def following(order, houses, part, counts):
    for candidate in order[order.index(part)+1:]:
        if candidate not in houses or counts[houses[candidate][0]] in houses[candidate][1]:
            return candidate
    return None


class StaffSigns:
    def __init__(self, route):
        self.order=route.order
        self.houses={k:(parent,list(visits)) for k,(parent,_,visits) in route.houses.items()}
        self.targets=defaultdict(list)
        self.commands=defaultdict(list)
        counts=Counter()
        jumps=defaultdict(list)
        skip_endings=defaultdict(list)
        steps=route.steps
        for i,(src,visit) in enumerate(steps):
            counts[src]+=1
            dst=steps[i+1][0] if i+1<len(steps) else None
            played=self.houses[src][1][visit] if src in self.houses else visit+1
            if dst!=following(self.order,self.houses,src,counts):
                jumps[src,dst].append(played)
            elif src in self.houses and dst is not None and self.order.index(dst)>self.order.index(src)+1:
                skip_endings[src,dst].append(played)
        repeated=False
        markers={'segno':[], 'coda':[]}
        for (src,dst),visits in jumps.items():
            number=0
            if dst is None:
                kind='fine'
            elif self.order.index(dst)>self.order.index(src):
                kind='coda'
            elif not repeated and counts[src]==1 and counts[dst]==2:
                kind='repeat'
                repeated=True
            else:
                kind='segno'
            if kind in markers:
                dests=markers[kind]
                if dst not in dests:dests.append(dst)
                number=dests.index(dst)+1
            if dst is not None and (kind,number) not in self.targets[dst]:
                self.targets[dst].append((kind,number))
            guard=visits if len(visits)<counts[src] else []
            self.commands[src].append((kind,number,guard,dst))
        self.numbered={k for k,places in markers.items() if len(places)>1}
        # 一房之后若还隔着整段二房，直接指向已有的回跳记号，纸谱和电子谱都能找到。
        for (src,dst),visits in skip_endings.items():
            if dst in markers['segno']:
                number=markers['segno'].index(dst)+1
                self.commands[src].append(('to-segno',number,visits if len(visits)<counts[src] else [],dst))

    def padding(self,part):
        return sum(8 if kind=='repeat' else 27 for kind,_,_,_ in self.commands[part])

    def draw(self,part,start,end,left,right,top):
        """起点和终点各占自己的弦内位置，避开实际拨弦的数字。"""
        marks=[]
        def text(x,y,label,size=8):
            return f'<text x="{x:g}" y="{y:g}" font-size="{size}" font-weight="bold" text-anchor="middle">{label}</text>'
        def icon(kind,x,y,num):
            if kind=='coda':
                shape='<circle r="4" fill="none" stroke="currentColor"/><path d="M-6 0H6 M0 -6V6" fill="none" stroke="currentColor" stroke-width="1.2"/>'
            else:
                shape=('<path d="M3 -5 C-2 -8 -6 -3 -2 0 L1 2 C4 5 0 8 -3 5 M-5 6L5 -6" '
                       'fill="none" stroke="currentColor" stroke-width="1.6"/><circle cx="-4.5" cy="-1.6" r="1"/><circle cx="4.5" cy="1.6" r="1"/>')
            suffix=text(7,6,num,5.5) if kind in self.numbered else ''
            return f'<g transform="translate({x:g} {y:g})">'+shape+suffix+'</g>'
        def repeat(x,side):
            return (f'<path d="M{x:g} {top:g}v30" stroke="currentColor" stroke-width="2.1"/>'
                    f'<path d="M{x+side*2.4:g} {top:g}v30" stroke="currentColor" stroke-width=".7"/>'
                    +''.join(f'<circle cx="{x+side*5:g}" cy="{top+y:g}" r="1.15"/>' for y in (9,21)))
        if start:
            if part in self.houses:
                nums=','.join(map(str,self.houses[part][1]))+'.'
                marks.append(f'<g class="volta-start"><rect x="1" y="{top+1:g}" width="{left-2:g}" height="12" fill="white"/>'
                             f'<path d="M1 {top+9:g}v-8h{left-2:g}" fill="none" stroke="currentColor"/>'
                             +text(left/2,top+10,nums,7)+'</g>')
            for kind,n in self.targets[part]:
                y=top+(22 if part in self.houses else 15)
                body=repeat(left-6,1) if kind=='repeat' else (
                    f'<rect x=".5" y="{y-7:g}" width="16" height="14" fill="white"/>'+icon(kind,8,y,n))
                marks.append(f'<g data-landmark="{kind}" data-number="{n}" data-part="{part}">'+body+'</g>')
        if end:
            if part in self.houses:
                marks.append(f'<path data-volta-end="{part}" d="M{right-4:g} {top+1:g}h4v5" fill="none" stroke="currentColor" stroke-width="1"/>')
            x=right-self.padding(part)
            for kind,n,visits,dst in self.commands[part]:
                width=8 if kind=='repeat' else 27
                center=x+width/2
                if kind=='repeat':body=repeat(x+width-1,-1)
                else:
                    body=f'<rect x="{x+.5:g}" y="{top+1:g}" width="{width-1}" height="28" fill="white"/>'
                    if visits:body+=text(center,top+8,','.join(map(str,visits))+'.',6.8)
                    y=top+(19 if visits else 16)
                    if kind in ('coda','to-segno'):
                        body+=text(center-6,y+2,'To',7.5)+icon('segno' if kind=='to-segno' else kind,center+5,y,n)
                    elif kind=='segno':body+=text(center,y+2,'D.S.'+(str(n) if kind in self.numbered else ''),8)
                    else:body+=text(center,y+2,'Fine',8)
                attrs=f'data-jump="{kind}" data-number="{n}" data-part="{part}"'
                marks.append(f'<a href="#part-{dst}" {attrs}>{body}</a>' if dst is not None else f'<g {attrs}>{body}</g>')
                x+=width
            if part==self.order[-1]:
                marks.append(f'<path d="M{right-2:g} {top:g}v30" stroke="currentColor" stroke-width="1.6"/>')
        return ''.join(marks)


def read_signs(order, endings, landmarks, jumps, expected_steps):
    """从纸上的房号和记号读出每一步，并与电子谱里可点的目的地交叉核对。"""
    houses={}
    for i,part in enumerate(order):
        if part in endings:
            if not i:raise ValueError('房号前缺少共用段')
            prev=order[i-1]
            parent=houses[prev][0] if prev in houses else prev
            houses[part]=parent,endings[part]
    counts=Counter();steps=[];part=order[0]
    while part is not None and len(steps)<=expected_steps:
        steps.append((part,counts[part]));counts[part]+=1
        current_pass=counts[houses[part][0]] if part in houses else counts[part]
        active=[j for j in jumps if j['part']==part and (not j['visits'] or current_pass in j['visits'])]
        if len(active)>1:raise ValueError('同一遍遇到两个跳转')
        if not active:
            part=following(order,houses,part,counts)
            continue
        j=active[0]
        if j['kind']=='fine':part=None;continue
        sign='segno' if j['kind']=='to-segno' else j['kind']
        targets=[m['part'] for m in landmarks if (m['kind'],m['number'])==(sign,j['number'])]
        if targets!=[j['target']]:raise ValueError('六线谱上的跳转与目标记号不配对')
        part=targets[0]
    if part is not None or len(steps)!=expected_steps:raise ValueError('按谱面反复记号无法走完整首歌')
    return steps
