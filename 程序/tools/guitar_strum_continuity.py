"""把录音起音、吉他多音簇和可编辑小节放到同一拍轴上。"""
from bisect import bisect_left
from collections import Counter

from accompaniment_analysis import SongClock
import default_guitar_song_plan as legacy
import default_guitar_song_plan_v21 as acoustic
from vocal_guitar_strum_evidence import metrics, project_bars

OPENING = dict(guitar_share=.80, r3=.45, r2=.75, ge3_per_4beat=3., chord_match=.70)
RULES = dict(opening_hits=3, rival=.15, min_other=12, share=.55, recurring_bars=4,
             recurring_slots=3, alignment=.60, decay_db=6., grid=120, max_gap=480)


def _attacks(project):
    clock = SongClock(project['accepted_vocal_project'])
    ticks = []
    for texture in project['shared_analysis'].get('measure_textures',()):
        seconds = [a['seconds'] for a in texture.get('attacks',()) if a.get('seconds') is not None]
        if seconds:
            ticks.extend(round(clock.tick(s),3) for s in seconds)
        else:
            ticks.extend(texture['start_tick']+t for t in texture.get('attack_grid_ticks',()))
    return sorted(set(ticks))


def match(slots, expected):
    return 2*len(set(slots).intersection(expected))/max(1,len(slots)+len(expected))


def connected(left,right,sections):
    return (left['end_tick']==right['start_tick']
            and right['ranges'][0][0]-left['ranges'][-1][1] <= RULES['max_gap']
            and not acoustic._interlude(left,right,sections))


def observe(project,bars,evidence):
    shared = project['shared_analysis']
    attacks = _attacks(project)
    stats = project_bars(project,bars,evidence)
    grid = RULES['grid']
    for i,(b,r) in enumerate(zip(bars,stats)):
        a,z = b['start_tick'],b['end_tick']
        f = legacy._features([b],shared,project['accepted_vocal_project'])
        strong = (f['drum_ratio']>=acoustic.RULES['strong_drum_ratio']
                  and f['drum_rms']>=acoustic.RULES['strong_drum_rms'])
        heard = [t for x,y in b['ranges'] for t in attacks[bisect_left(attacks,x):bisect_left(attacks,y)]]
        def phases(ticks):
            return sorted({round((t-a)/grid)*grid for t in ticks if round((t-a)/grid)*grid < z-a})
        levels = [w.get('accompaniment_rms',0.) for w in shared.get('harmony_windows',())
                  if a<=w['start_tick']<z]
        beats = (z-a)//(720 if b['meter']=='6/8' else 480)
        decay = (len(levels)>=max(3,beats) and all(x>y for x,y in zip(levels,levels[1:]))
                 and legacy._db(levels[0],levels[-1])>=RULES['decay_db'])
        linked = bool(i and connected(bars[i-1],b,shared.get('sections',())))
        previous = stats[i-1] if i else {}
        cadence = (linked and decay and len(heard)<=1 and not r['ge2']
                   and (previous['ge2']>=3 or len(previous['heard'])>=3))
        r.update(rms=f['accompaniment_rms'],hit=r['valid'] and not acoustic._reject(r),
                 strong_drums=strong,heard=heard,slots=phases(heard),guitar_slots=phases(r['onsets']),
                 linked=linked,cadence=cadence,levels=levels)
    return {r['measure']:r for r in stats}


def qualify(bars,details,sections,timeline):
    """分母和开头八小节只使用原窗口。任何局部补扫都不会增加资格票。"""
    reference = sorted({n for s in sections if s['reference_strum'] for n in s['measures']})
    valid = [b for b in bars if details[b['measure']]['valid']]
    others = [b['measure'] for b in valid if b['measure'] not in reference]
    hits = [n for n in others if details[n]['hit']]
    first = valid[:8]
    opening = [details[b['measure']] for b in first]
    windows = []
    for group in (opening[:4],opening[4:]):
        m = metrics(group)
        weak = sum(r['hit'] and not r['strong_drums'] for r in group)
        windows.append(dict(metrics=m,weak_hits=weak,passed=weak>=RULES['opening_hits']
                            and all(m[k]>=v for k,v in OPENING.items())
                            and max(m['piano_share'],m['strings_share']) < RULES['rival']))
    # 老工程若没有织体轨，压缩证据里的实测吉他起音仍可构建节奏轮廓。
    has_attacks = any(r['slots'] for r in opening)
    votes = Counter(t for r in opening for t in (r['slots'] if has_attacks else r['guitar_slots']))
    profile = sorted(t for t,count in votes.items() if count>=RULES['recurring_bars'])
    aligned = sum(match(r['guitar_slots'],profile)>=RULES['alignment'] for r in opening)
    gaps = any(not connected(a,b,timeline) for a,b in zip(first,first[1:]))
    gaps |= any(y[0]-x[1]>RULES['max_gap'] for b in first for x,y in zip(b['ranges'],b['ranges'][1:]))
    failures = [name for name,bad in (
        ('opening_gap',len(first)<8 or gaps),
        ('first_bar',not opening or not opening[0]['hit'] or opening[0]['strong_drums']),
        ('opening_purity',not all(w['passed'] for w in windows)),
        ('rhythm',len(profile)<RULES['recurring_slots'] or aligned<2*RULES['opening_hits']),
        ('support',len(others)<RULES['min_other'] or len(hits)<RULES['share']*len(others))) if bad]
    return dict(qualified=not failures,reasons=failures,reference_strum=reference,
                other_valid=others,other_hits=hits,opening=[b['measure'] for b in first],
                windows=windows,profile=profile,aligned=aligned)
