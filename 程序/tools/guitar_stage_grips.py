"""为弹唱版选择可实际拨出的低把位，常用七和弦允许临时松指弹五音。"""
from collections import Counter
from functools import lru_cache
from itertools import combinations

from accompaniment_analysis import CHORD_TYPES
from accompaniment_arrange import TUNING, grip_info
from guitar_full_grips import song_grip
from guitar_grip_library import common_grips, fret_map

NAMES=('C','D♭','D','E♭','E','F','F♯','G','A♭','A','B♭','B')
BASS_NAMES={'D':{6:'F♯'},'A':{1:'C♯'},'E':{8:'G♯'},'B':{3:'D♯'}}


@lru_cache(maxsize=512)
def shape(root,quality,bass,capo):
    options=[]
    for base in dict.fromkeys((bass,root)):
        options.extend(fret_map(e) for e in common_grips(root,quality,base,capo))
    usual=dict(song_grip(root,quality,bass,capo,compact=True))
    if usual:options.append(usual)
    for full in tuple(options):
        info=grip_info(full)
        if not info:continue
        barre=info['barre']
        if not barre or barre[1]-barre[0]<4:continue
        tones={(TUNING[s]+f)%12 for s,f in full.items()}
        for strings in combinations(full,4):
            compact={s:full[s] for s in strings}
            if {(TUNING[s]+f)%12 for s,f in compact.items()}==tones:
                options.append(compact)
    choices=[]
    for frets in options:
        bass_strings=[s for s,f in frets.items() if (TUNING[s]+f+capo)%12==bass]
        if not bass_strings:continue
        low=max(bass_strings)
        if bass!=root and low<4:continue
        info=grip_info(frets)
        if not info:continue
        barre=info['barre']
        wide=bool(barre and barre[1]-barre[0]>=4)
        cost=(max(frets.values())>5,wide, max(0,info['position']-1),info['finger_count'],
              max(frets.values()),sum(f>0 for f in frets.values()))
        choices.append((cost,frets,low))
    if not choices:return None
    _,frets,low=min(choices,key=lambda x:x[0])
    pc=(root-capo)%12
    root_name={1:'C♯',8:'G♯'}.get(pc,NAMES[pc]) if quality.startswith('m') and not quality.startswith('maj') or quality=='dim' else NAMES[pc]
    name=root_name+quality
    if root!=bass:
        pc=(bass-capo)%12
        name+='/'+BASS_NAMES.get(name,{}).get(pc,NAMES[pc])
    return dict(name=name,root=root,quality=quality,bass=bass,capo=capo,barre=grip_info(frets)['barre'],
                frets={str(s):f for s,f in frets.items()},low=low)


def simpler(quality):
    if quality.startswith('maj'):return ''
    if quality.startswith('m') and not quality.startswith('maj'):return 'm'
    if quality in ('sus2','sus4','7','dim','aug'):return quality
    return ''


def choose(previous,windows,capo,played,instrumental=False,joint=False):
    votes=Counter((h['root_pc'],h['quality'],h.get('bass_pc',h['root_pc'])) for h in previous
                  if h.get('root_pc') is not None and h.get('name')!='N.C.')
    raw=[w['selected'] for w in windows if w.get('selected',{}).get('root_pc') is not None]
    raw_votes=Counter((h['root_pc'],h['quality']) for h in raw)
    if not votes and not raw_votes:return None
    if votes:root,q,bass=votes.most_common(1)[0][0]
    else:root,q=raw_votes.most_common(1)[0][0];bass=root
    # 少见的增减和弦若与该拍连续的原声三和弦相冲突，先还原原声的和弦与低音。
    if raw_votes and not instrumental:
        (rr,rq),count=raw_votes.most_common(1)[0]
        if ((q in ('aug','dim') and rq in ('','m') or joint and rq in ('','m','7','sus2','sus4','m7','maj7'))
                and count>=len(raw)*.75):
            root,q,bass=rr,rq,rr
            lows=[max(range(12),key=w['bass_chroma'].__getitem__) for w in windows
                  if w.get('bass_chroma') and max(w['bass_chroma'])>.55]
            if lows:
                low,n=Counter(lows).most_common(1)[0]
                if n*3>=len(raw)*2 and (low-root)%12 in CHORD_TYPES[q]:
                    bass=low
    plain=simpler(q)
    if q in ('m7','maj7','add9','madd9','9','maj9','m9','6','m6'):
        character={(root+i)%12 for i in CHORD_TYPES.get(q,())}-{(root+i)%12 for i in CHORD_TYPES.get(plain,())}
        # 常用的七和弦保留确实反复弹出的色彩音。只碰一下的加音用六线谱临时标品。
        if not any(played.get(pc,0) for pc in character) or q not in ('m7','maj7') or not shape(root,q,bass,capo):
            q=plain
    for quality in dict.fromkeys((q,plain,'m' if 3 in CHORD_TYPES.get(q,()) else '')):
        for low in dict.fromkeys((bass,root)):
            result=shape(root,quality,low,capo)
            if result:return result
    return None


def revoice(notes,grip):
    """逐音保留绝对音高和时值；只试手型附近的弦，检查同时发声的手指能否按住。"""
    held={int(s):f for s,f in grip['frets'].items()}
    result=[];active={}
    for note in sorted(notes,key=lambda n:n['start_tick']):
        pitch=note['pitch_midi'];start=note['start_tick']
        active={s:v for s,v in active.items() if v[1]>start}
        choices=[]
        for string in TUNING:
            base=held.get(string)
            fret=pitch-grip['capo']-TUNING[string]
            if string in active or not 0<=fret<=max(4,max(held.values())):continue
            if base is not None and fret!=base and fret!=0 and abs(fret-base)>2:continue
            actual={**held,**{s:v[0] for s,v in active.items()},string:fret}
            info=grip_info(actual)
            if info is not None and info['finger_count']<=4:
                choices.append(((base!=fret,base is None,string!=note['string'],fret if base is None else abs(base-fret)),string,fret))
        if not choices:return None
        _,string,fret=min(choices)
        result.append({**note,'string':string,'fret':fret})
        active[string]=(fret,note['end_tick'])
    return result


def picking(grip,low_first,index):
    frets={int(s):f for s,f in grip['frets'].items()}
    if low_first:
        return grip['low'],frets[grip['low']]
    high=sorted((s for s in frets if s<grip['low']),reverse=True) or sorted(frets,reverse=True)
    def rank(upper):
        pcs={(TUNING[s]+frets[s]+grip['capo'])%12 for s in (grip['low'],*upper)}
        return len(pcs),-sum(upper)
    order=max(combinations(high,min(3,len(high))),key=rank)
    sweep=(*order,*order[-2::-1]) if len(order)>1 else order
    s=sweep[(index-1)%len(sweep)]
    return s,frets[s]

