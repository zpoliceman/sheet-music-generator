"""把左手参考图排在音乐时间线上。六线谱、人声和实际演奏数据只读。"""
from platform_runtime import MODEL_PYTHON
from bisect import bisect_left
from copy import deepcopy
from pathlib import Path
from xml.etree import ElementTree as ET
import json
import subprocess

NS='{http://www.w3.org/2000/svg}'


def at_tick(unit,tick):
    points=unit['clock_points']
    by_time={t:x for x,t in points.items()}
    if tick in by_time:
        return by_time[tick]
    left,right=unit['source_edges']
    by_time.setdefault(0,min(left,min(points)-1))
    by_time.setdefault(unit['time_duration'],max(right,max(points)+1))
    times=sorted(by_time)
    i=bisect_left(times,tick)
    if tick not in by_time:
        a,b=times[i-1],times[i]
        x=by_time[a]+(by_time[b]-by_time[a])*(tick-a)/(b-a)
    else:
        x=by_time[tick]
    points[x]=tick
    unit['centers']=sorted(points)
    return x


def attach(units,charts,plan,guide):
    shapes={key:ET.fromstring(svg) for key,svg in guide['templates'].items()}
    charts.clear()
    timeline=plan['actual_measure_timeline']
    spans=guide['spans']
    changes=[s for s in spans if s['changed']]
    first_guitar={int(b):a for b,a in plan.get('first_performance_guitar',{}).items()}
    entries_to_show=set()
    for group in plan.get('repeat_groups',[]):
        if group['second_first'] in first_guitar:
            entries_to_show.update((group['canonical_first'],group['canonical_last']+1,group['second_last']+1))
    totals={}
    def entries(unit, number, repeats=()):
        bar=timeline[number-1]
        start,end=bar['start_tick'],bar['end_tick']
        selected={s['start']:s for s in changes if start<=s['start']<end}
        if number in entries_to_show:
            active=next((s for s in spans if s['start']<=start<s['end']),None)
            if active:
                selected.setdefault(start,active)
        # 反复段的同一印刷小节可从两个不同的和弦进入。
        for alt_number in repeats:
            alt=timeline[alt_number-1]['start_tick']
            for s in changes:
                if not alt<=s['start']<alt+end-start:
                    continue
                tick=start+s['start']-alt
                match=next((v for v in spans if v['start']<=tick<v['end'] and v['shape']==s['shape']),None)
                if match:
                    selected.setdefault(tick,match)
        result=[]
        for tick,s in sorted(selected.items()):
            key=s['shape']
            original=shapes[key]
            name=original.find(NS+'text').text
            charts.setdefault(key,dict(node=original,name=name,label=name,center=0,grip=guide.get('grips',{}).get(key)))
            e=deepcopy(original)
            e.set('data-start-tick',str(tick));e.set('data-end-tick',str(min(end,s['end'])))
            e.set('data-plan-id',s['chord']);e.set('data-chord-id',s['chord'])
            e.set('data-guide-role',s['role'])
            result.append(dict(key=key,node=e,time_tick=tick-start,old_x=at_tick(unit,tick-start)))
            totals[s['role']]=totals.get(s['role'],0)+1
        return result
    for unit in units:
        n=unit['number']
        block=unit['block']
        others=[o['first']+n-block['canonical_first'] for o in block['occurrences'][1:]]
        different={v['source_measure'] for v in unit['variants']}
        unit['charts']=entries(unit,n,[a for a in others if a not in different and a not in first_guitar])
        unit['extras']=[e for e in unit['extras'] if e.get('y')!='140' or e.get('fill')!='#254c48']
        for variant in unit['variants']:
            variant['charts']=entries(unit,variant['source_measure'])
    return totals


def prepare(project_file,evidence,units,charts,plan):
    program=Path(__file__).resolve().parents[2]
    data=evidence/'左手参考图.json'
    subprocess.run([str(MODEL_PYTHON),'-B','-X','utf8',
                    str(program/'tools/guitar_print_guides.py'),str(project_file),str(data)],check=True)
    guide=json.loads(data.read_bytes())
    return attach(units,charts,plan,guide)

