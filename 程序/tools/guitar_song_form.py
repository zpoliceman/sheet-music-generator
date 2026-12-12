"""按唱词、演唱音高和原伴奏找可共用的整段。小节号只用于最后定位。"""
from bisect import bisect_right
from collections import defaultdict
from difflib import SequenceMatcher
from itertools import combinations
from math import sqrt
import re
import hashlib
import json
from statistics import median


def source_digest(project):
    guitar = project['arrangements']['guitar']
    if 'instrumental_voice_replay' in guitar:
        # The same performed score may be reopened from a print source or
        # from a generation seed. Its storage location does not alter the music.
        guitar = {k:v for k,v in guitar.items() if k != 'instrumental_voice_replay'}
    data=[project['accepted_vocal_project'],guitar,
          project.get('bar_boundary_revision'),project['shared_analysis'].get('harmony_windows'),
          project['shared_analysis'].get('sections')]
    if project.get('right_hand_selection'):
        data.append(project['right_hand_selection'])
    if project.get('harmony_v2'):
        data.append(project['harmony_v2'].get('digest'))
    return hashlib.sha256(json.dumps(data,ensure_ascii=False,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def sung_lines(voice, bars):
    starts = [b['start_seconds'] for b in bars]
    by_line = defaultdict(list)
    melody = defaultdict(list)
    for ch in voice['lyrics']['characters']:
        if ch.get('start_seconds') is not None:
            by_line[ch['line_index']].append(ch)
    for n in voice.get('quantized_notes', []):
        if n.get('role') == 'main' and n.get('pitch_midi') is not None:
            melody[n.get('line_index')].append(n['pitch_midi'])
    return [dict(words=re.sub(r'[^\w]', '', ''.join(c['text'] for c in chars)).casefold(),
                 bar=max(0,bisect_right(starts,chars[0]['start_seconds'])-1),
                 pitches=melody[line]) for line,chars in sorted(by_line.items())]


def lyric_refrain(lines):
    groups = defaultdict(list)
    for i in range(len(lines)-1):
        key = tuple(r['words'] for r in lines[i:i+2])
        if all(key) and sum(map(len,key)) >= 4:
            groups[key].append(i)
    best = None
    for hits in groups.values():
        if len(hits)<2:
            continue
        length = 2
        while (hits[-1]+length<len(lines) and length<min(b-a for a,b in zip(hits,hits[1:]))
               and len({lines[i+length]['words'] for i in hits})==1):
            length+=1
        weight = (len(hits)-1)*sum(len(x['words']) for x in lines[hits[0]:hits[0]+length])
        if best is None or weight>best[0]:
            best=(weight,hits,length)
    return (best[1],best[2]) if best else ([],0)


def similar_verse(left,right):
    scores=[]
    for a,b in zip(left,right):
        aa,bb=a['pitches'],b['pitches']
        if aa and bb:
            scores.append(SequenceMatcher(None,aa,bb,autojunk=False).ratio())
    return bool(scores) and median(scores)>=.48


def profile_similarity(a,b):
    den=sqrt(sum(x*x for x in a)*sum(x*x for x in b))
    return sum(x*y for x,y in zip(a,b))/den if den else 0.


def find_sections(project,bars,editable,profiles,capos):
    lines=sung_lines(project['accepted_vocal_project'],bars)
    chorus,common_lines=lyric_refrain(lines)
    if not chorus:
        return []
    candidates=[]
    # 第二次副歌之前，与第一遍主歌同长度、同旋律的唱词才适合作为第二遍主歌。
    first=chorus[0]
    if first>=2:
        verse=[0]
        for previous,ref in zip(chorus,chorus[1:]):
            other=ref-first
            if other>=previous+common_lines and similar_verse(lines[:first],lines[other:ref]):
                verse.append(other)
        if len(verse)>1:
            candidates.append(('主歌',[lines[i]['bar'] for i in verse],
                               min(lines[i+first]['bar']-lines[i]['bar'] for i in verse)))
    starts=[lines[i]['bar'] for i in chorus]
    lyric_end=min(lines[min(i+common_lines,len(lines)-1)]['bar']-lines[i]['bar'] for i in chorus)
    candidates.append(('副歌',starts,min(max(lyric_end,4),min(b-a for a,b in zip(starts,starts[1:])))))
    result=[]
    occupied=set()
    for name,hits,length in candidates:
        runs=[]; run=[]
        for offset in range(length):
            ids=[n+offset for n in hits]
            if max(ids)>=len(bars):break
            signature={(tuple(bars[n]['meter']),bars[n]['end_tick']-bars[n]['start_tick'],capos[n]) for n in ids}
            if (len(signature)==1 and all(n in editable and n not in occupied for n in ids)
                    and all(profile_similarity(profiles[a],profiles[b])>=.55 for a,b in combinations(ids,2))):
                run.append(offset)
            elif run:
                runs.append(run);run=[]
        if run:runs.append(run)
        for r in sorted(runs,key=len,reverse=True):
            if len(r)<4:continue
            affinity=min(sum(profile_similarity(profiles[a+i],profiles[b+i]) for i in r)/len(r)
                         for a,b in combinations(hits,2))
            if affinity<.68:continue
            points=[n+r[0] for n in hits]
            result.append(dict(name=name,starts=points,length=len(r),similarity=round(affinity,3)))
            occupied.update(n+i for n in points for i in range(len(r)))
            break
    # 前一遍转入另一拍号时，后两遍仍可共用后半段。按歌词字符比对，
    # 同一句在某一遍分成两行时也能找到相同的结尾。
    core=next((g for g in result if g['name']=='副歌'),None)
    if core and len(chorus)>=3:
        chars=project['accepted_vocal_project']['lyrics']['characters']
        clock=[b['start_seconds'] for b in bars]
        tails=[]
        for i in chorus[1:]:
            at=lines[i]['bar']
            tails.append([(letter, max(0,bisect_right(clock,c['start_seconds'])-1))
                          for c in chars if c.get('start_seconds') is not None
                          and c['start_seconds']>=bars[at]['start_seconds']
                          for letter in re.sub(r'[^\w]','',c['text']).casefold()])
        # 同段进入前的拖音可能占据起唱小节的前半拍；从本遍首句定位。
        for i,t in zip(chorus[1:],tails):
            k=''.join(c for c,b in t).find(lines[i]['words'])
            if k>0:del t[:k]
        common=[]
        for col in zip(*tails):
            if len({c for c,b in col})!=1:break
            common.append(col)
        hits=[n+core['length'] for n in core['starts'][1:]]
        if common:
            size=min(b-n+1 for (_,b),n in zip(common[-1],hits))
            end=0
            for off in range(max(0,size)):
                ids=[a+off for a in hits]
                if (any(n in occupied or n not in editable for n in ids)
                        or any(profile_similarity(profiles[a],profiles[b])<.55 for a,b in combinations(ids,2))
                        or len({(tuple(bars[n]['meter']),capos[n],bars[n]['end_tick']-bars[n]['start_tick']) for n in ids})!=1):break
                end+=1
            if end>=4:
                affinity=min(sum(profile_similarity(profiles[a+i],profiles[b+i]) for i in range(end))/end
                             for a,b in combinations(hits,2))
                if affinity>=.68:
                    result.append(dict(name='副歌后半',starts=hits,length=end,similarity=round(affinity,3)))
    return result


def _same_words(a, b):
    if not a or not b:
        return False
    if a == b:
        return True
    return (min(len(a), len(b)) >= 4
            and min(len(a), len(b)) >= .75 * max(len(a), len(b))
            and SequenceMatcher(None, a, b, autojunk=False).ratio() >= .80)


def _complete_phrase_ok(bars, starts, length, matched_lines=0):
    """Require >=8 non-pickup bars, or >=6 non-pickup bars with >=2 matched sung lines and >=12s."""
    non_pickup = min(sum(not b.get('pickup') for b in bars[s:s+length]) for s in starts)
    if non_pickup >= 8:
        return True
    if non_pickup < 6 or matched_lines < 2:
        return False
    seconds = min(bars[s+length-1]['end_seconds'] - bars[s]['start_seconds'] for s in starts)
    return seconds >= 12.0


def long_sections(project,bars,editable,profiles,capos):
    """已有长段优先；三次起唱中有转调时，分开比较每对连续相同的唱句。"""
    voice=project['accepted_vocal_project']
    lines=sung_lines(voice,bars)
    chars=voice['lyrics']['characters']

    def lines_inside(start, length):
        return sum(start - 1 <= l['bar'] < start + length for l in lines)

    groups=[]
    for g in find_sections(project,bars,editable,profiles,capos):
        matched_lines = min(lines_inside(s, g['length']) for s in g['starts'])
        if _complete_phrase_ok(bars, g['starts'], g['length'], matched_lines):
            item = g.copy()
            if g['length'] < 8:
                item['complete_phrase'] = True
            groups.append(item)
    def compatible(a,b):
        return (bars[a]['meter']==bars[b]['meter'] and capos[a]==capos[b]
                and bars[a]['end_tick']-bars[a]['start_tick']==bars[b]['end_tick']-bars[b]['start_tick']
                and profile_similarity(profiles[a],profiles[b])>=.55)
    def first_words(i):
        bar=bars[i]
        a,z=bar['start_seconds'],bar['end_seconds']
        return ''.join(c['text'] for c in chars if c.get('start_seconds') is not None
                       and a<=c['start_seconds']<a+(z-a)*.5)
    occupied={start+k for g in groups for start in g['starts'] for k in range(g['length'])}
    for g in groups:
        before=[i-1 for i in g['starts']]
        if min(before)<0 or any(i in occupied for i in before):
            continue
        words=[first_words(i) for i in before]
        # 句首弱起在前一小节末时留给上段。句首已唱满半小节时，保留各遍原过门另列吉他。
        if (all(compatible(before[0],j) for j in before[1:]) and len(words[0])>=3
            and len({w[:3] for w in words})==1 and all(any(l['bar']==i for l in lines) for i in before)):
            g['starts']=before;g['length']+=1;occupied.update(before)
    candidates=[]
    for a,b in combinations(range(len(lines)),2):
        j=0
        while b+j<len(lines) and a+j<b and _same_words(lines[a+j]['words'], lines[b+j]['words']):
            if abs((lines[a+j]['bar']-lines[a]['bar'])-(lines[b+j]['bar']-lines[b]['bar']))>1:break
            j+=1
        if j<2 or (a and b and _same_words(lines[a-1]['words'], lines[b-1]['words'])):
            continue
        x,y=lines[a]['bar'],lines[b]['bar']
        end=min(lines[a+j-1]['bar']-x,lines[b+j-1]['bar']-y)+1
        lead=0
        if a>=3 and similar_verse(lines[a-3:a],lines[b-3:b]):
            lead=min(3,x-lines[a-3]['bar'],y-lines[b-3]['bar'])
        run=[]
        for k in range(-lead,min(end,y-x)+1):
            good=(k<min(end,y-x) and x+k>=0 and y+k<len(bars) and x+k in editable and y+k in editable
                  and compatible(x+k,y+k) and x+k not in occupied and y+k not in occupied)
            if good:
                run.append(k)
            elif run:
                s1, s2, rlen = x+run[0], y+run[0], len(run)
                if _complete_phrase_ok(bars, [s1, s2], rlen, j):
                    aff=sum(profile_similarity(profiles[x+v],profiles[y+v]) for v in run)/rlen
                    if aff>=.68:candidates.append((rlen,aff,s1,s2,rlen<8))
                run=[]
    for length,aff,x,y,short_complete in sorted(candidates,reverse=True):
        indices={s+i for s in (x,y) for i in range(length)}
        if len(indices)==2*length and not indices.intersection(occupied):
            has_later_chorus = any(g['name']=='副歌' and g['starts'][0]>x for g in groups)
            label = '主歌' if has_later_chorus and not any(g['name']=='主歌' for g in groups) else '副歌'
            item = dict(name=label,starts=[x,y],length=length,similarity=round(aff,3))
            if short_complete:
                item['complete_phrase'] = True
            groups.append(item)
            occupied.update(indices)
    # 变调夹或实际调性不同的遍次各自编排。其余相同调性的两遍仍可共用。
    from guitar_capo import capo_at
    segments=voice.get('notation',{}).get('key_segments',[])
    guitar=project['arrangements']['guitar']
    capo_changes=guitar.get('configuration',{}).get('capo_segments',[])
    def clock(i):
        bar=bars[i]; a,z=bar['start_tick'],bar['end_tick']
        ticks={a}|{s['start_tick'] for s in [*segments,*capo_changes] if a<s.get('start_tick',0)<z}
        result=[]
        for t in sorted(ticks):
            key=next((e['key'] for e in reversed(segments) if e.get('start_tick',0)<=t),
                     voice.get('notation',{}).get('key',{}))
            state=(key.get('tonic_pc'),key.get('mode'),capo_at(guitar,t))
            if not result or result[-1][1]!=state:result.append((t-a,state))
        return (tuple(bar['meter']),z-a,tuple(result))
    clocks=[clock(i) for i in range(len(bars))]
    matched=[]
    for g in groups:
        floor = 6 if g.get('complete_phrase') else 8
        compatible_starts=defaultdict(list)
        for start in g['starts']:
            if sum(not b.get('pickup') for b in bars[start:start+g['length']])>=floor:
                compatible_starts[tuple(clocks[start:start+g['length']])].append(start)
        matched.extend({**g,'starts':starts} for starts in compatible_starts.values() if len(starts)>1)
    return matched


def reading_blocks(count,groups):
    """首次遇到一段时印一次。按各次出现位置反向展开，必须恰好逐小节走完整曲。"""
    entries={n:(g,p) for g in groups for p,n in enumerate(g['starts'])}
    blocks=[];route=[]; shared={}
    cursor=0
    while cursor<count:
        if cursor in entries:
            g,visit=entries[cursor]
            key=(g['name'],tuple(g['starts']))
            if key not in shared:
                shared[key]=len(blocks)
                blocks.append(dict(name=g['name'],starts=g['starts'],length=g['length']))
            block=shared[key]
            length=g['length']
        else:
            stop=min((n for n in entries if n>cursor),default=count)
            length=stop-cursor;block=len(blocks);visit=0
            blocks.append(dict(name='',starts=[cursor],length=length))
        route.append(dict(block=block,visit=visit))
        cursor+=length
    expanded=[n for r in route for b in [blocks[r['block']]]
              for n in range(b['starts'][r['visit']],b['starts'][r['visit']]+b['length'])]
    if expanded!=list(range(count)):
        raise ValueError('反复路线展开时漏掉或重复了小节。')
    return blocks,route

