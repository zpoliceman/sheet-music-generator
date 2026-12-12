"""把演奏顺序和纸上顺序分开。房子排在所属主歌或副歌旁边。"""
from collections import Counter, defaultdict
from html import escape
import json
from pathlib import Path
from copy import deepcopy


def confirmed_form(project):
    path = Path(__file__).resolve().parents[2] / 'data' / 'song_form_reviews.json'
    mix = project['accepted_vocal_project'].get('inputs', {}).get('mix_audio_sha256')
    return json.loads(path.read_bytes()).get(mix, {}) if path.is_file() else {}


def house_number(n):
    return '一二三四五六七八九'[n-1] if 1 <= n <= 9 else str(n)


def four_bar_form(form, bars, capos):
    """房子后面的各遍若确实还有相同的伴奏，允许把它们印在共用段最后。"""
    if form.get('reconciled_harmony_digest'):
        return form
    blocks=form['blocks']
    remainder=sum(b['length'] for b in blocks)%4
    if not remainder:
        return form
    steps=form['route']
    measures=form['measures']
    def signature(i):
        bar=bars[i]
        ringing=sorted((note['string'],note['fret'],end-bar['start_tick'])
                       for j in range(i) for note in measures[j]['notes']
                       if (end:=bars[j]['start_tick']+note['at']+note['length'])>bar['start_tick'])
        return (bar['meter'],bar['end_tick']-bar['start_tick'],bar.get('pickup'),
                capos[i],ringing,measures[i])
    for k,b in enumerate(blocks):
        if len(b['starts'])<2 or steps[-1]['block']==k:
            continue
        following={steps[j+1]['block'] for j,s in enumerate(steps[:-1]) if s['block']==k}
        if (len(following)<2 or k in following or remainder%(len(following)-1)
                or any(s['block'] in following and (j==0 or steps[j-1]['block']!=k)
                       for j,s in enumerate(steps))):
            continue
        trim=remainder//(len(following)-1)
        if any(blocks[n]['length']<=trim for n in following):
            continue
        ends=[start+b['length'] for start in b['starts']]
        if any(signature(ends[0]+j)!=signature(end+j) for j in range(trim) for end in ends[1:]):
            continue
        updated=deepcopy(blocks)
        updated[k]['length']+=trim
        for n in following:
            updated[n]['starts']=[s+trim for s in blocks[n]['starts']]
            updated[n]['length']-=trim
        return {**form,'blocks':updated}
    return form


class ReadingRoute:
    def __init__(self, form, sections=(), bars=(), review=None):
        blocks = form['blocks']
        self.steps = [(s['block'], s['visit']) for s in form['route']]
        self.names = [b['name'] for b in blocks]
        self.exits = defaultdict(list)
        incoming = defaultdict(set)
        for (part, visit), (dest, _) in zip(self.steps, [*self.steps[1:], (None, 0)]):
            self.exits[part].append(dest)
            incoming[dest].add(part)
        self.houses = {}
        families = {}
        for part, block in enumerate(blocks):
            if block['name'] not in ('主歌', '副歌'):
                continue
            destinations = list(dict.fromkeys(self.exits[part]))
            if len(destinations)<2 or any(d is None or d==self.steps[0][0] or incoming[d]!={part} or
                    blocks[d]['name'] not in ('', '副歌后半') for d in destinations):
                continue
            families[part] = destinations
            for n,dest in enumerate(destinations,1):
                visits = [i+1 for i,d in enumerate(self.exits[part]) if d==dest]
                self.houses[dest] = (part, house_number(n)+'房', visits)
                self.names[dest] = block['name']+house_number(n)+'房'

        self.order = [i for part in range(len(blocks)) if part not in self.houses
                      for i in [part, *families.get(part, [])]]
        self.climax = None
        review = review or {}
        for k,(part,visit) in enumerate(self.steps):
            if not self.names[part]:
                if len(blocks)==1:
                    self.names[part]='全曲'
                elif k==0:
                    self.names[part]='前奏及起唱' if any(s['kind']=='intro' for s in sections) else '开头'
                elif k==len(self.steps)-1:
                    self.names[part]='尾声与尾奏' if any(s['kind']=='outro' for s in sections) else '尾声'
                else:
                    self.names[part]='连接段'
            if blocks[part]['name']=='副歌' and visit>0 and visit+1==len(blocks[part]['starts']):
                if review.get('last_chorus_is_climax'):
                    self.climax=(part,visit)
                prev=self.steps[k-1][0]
                if review.get('bridge_before_last_chorus') and self.names[prev]=='连接段':
                    self.names[prev]='桥段'
        duplicates=Counter(self.names)
        for i,name in enumerate(self.names):
            if duplicates[name]>1:
                self.names[i]=f"{name}（第{blocks[i]['starts'][0]+1}小节）"
        self.interludes=set()
        for i in self.houses:
            start=blocks[i]['starts'][0]
            if bars and any(s['kind']=='interlude' and
                    bars[start]['start_tick']<=s['start_tick']<bars[start+blocks[i]['length']-1]['end_tick']
                    for s in sections):
                self.interludes.add(i)

    def overview(self):
        lines=[[]]
        seen=set()
        for k,(part,visit) in enumerate(self.steps):
            if part in self.houses:
                parent,house,_=self.houses[part]
                if k==0 or self.steps[k-1][0]!=parent:
                    raise ValueError('房子在演奏顺序中没有紧跟所属的乐段')
                lines[-1][-1]+='（走'+house+'）'
            else:
                is_climax=(part,visit)==self.climax
                if part in seen or is_climax and lines[-1]:
                    lines.append([])
                    seen.clear()
                seen.add(part)
                name=('回' if visit else '')+self.names[part]
                lines[-1].append(name+'唱高潮' if is_climax else name)
        return lines

    def header(self, part):
        house=self.houses.get(part)
        bracket=''
        if house:
            bracket='<strong class="volta">'+', '.join(map(str,house[2]))+'.</strong>'
        detail='含间奏' if part in self.interludes else ''
        if self.climax and self.climax[0]==part:
            detail=f'第{self.climax[1]+1}遍唱高潮'
        return (f'<header data-block="{part}" id="part-{part}"><b>{bracket}'
                f'<span class="part-name">{escape(self.names[part])}</span></b><small>{detail}</small></header>')

    def footer(self, part, location=''):
        # 同一房子可能供第二、三遍共用，纸上只写一条方向，保留两个实弹遍次。
        choices=defaultdict(list)
        for k,(src,visit) in enumerate(self.steps):
            if src!=part:
                continue
            dest,dest_visit = self.steps[k+1] if k+1<len(self.steps) else (None,0)
            action='结束'
            if dest is not None:
                if dest in self.houses:
                    action='进'+self.names[dest]
                elif dest_visit:
                    action='回'+self.names[dest]+f'唱第{dest_visit+1}遍'
                    if (dest,dest_visit)==self.climax:
                        action+='（高潮）'
                else:
                    action='接'+self.names[dest]
            choices[dest,action].append(visit)
        directions=[]
        for (dest,action),visits in choices.items():
            prefix=''
            if len(choices)>1:
                played=self.houses[part][2] if part in self.houses else range(1,len(self.exits[part])+1)
                prefix='第'+'、'.join(str(played[v]) for v in visits)+'遍'
            label=escape(prefix+action)
            if dest is not None:
                label=f'<a href="#part-{dest}">{label}<i data-target="{dest}"></i></a>'
            directions.append('<span data-visits="'+' '.join(map(str,visits))+'">'+label+'</span>')
        return f'<div class="exit" data-from="{part}">'+escape(location)+'　'.join(directions)+'</div>'
