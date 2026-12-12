"""在演唱小节上按乐句评估力度，全曲一起选择主型。计数不含器乐和局部指型回退。"""
from collections import Counter
from math import log10
from statistics import median

from default_guitar_patterns import POLICY_VERSION, VERSION, for_meter


def _db(value, base):
    return round(20 * log10(max(.001, value) / max(.001, base)), 3)


def _phrases(bars):
    # 以四个完整演唱小节为观察窗。短间奏只造成时间空隙，不结束当前演唱乐句。
    phrase, full = [], 0
    for b in bars:
        if phrase and (full >= 4 or b['measure'] - phrase[-1]['measure'] > 3):
            yield phrase
            phrase, full = [], 0
        phrase.append(b)
        full += b['full']
    if phrase:
        yield phrase


def _features(group, shared, voice):
    spans = [(b['start_tick'], b['end_tick']) for b in group if b['full']] or [
        (b['start_tick'], b['end_tick']) for b in group]

    def inside(t):
        return any(a <= t < z for a,z in spans)

    rows = [w for w in shared.get('harmony_windows', ()) if inside(w['start_tick'])]
    melody = [n['pitch_midi'] for n in voice.get('quantized_notes', ())
              if inside(n['start_tick']) and n.get('pitch_midi') is not None and n.get('role','main') == 'main']
    texture = [t for t in shared.get('measure_textures', ()) if inside(t['start_tick'])]
    # 真实伴奏起音要反复落在奇数十六分格。鼓轨和人声起音都不参与此项。
    grids = [set(t.get('attack_grid_ticks', ())) for t in texture]
    flow = sum(t.get('kind') == 'arpeggio' and len(grid) >= 12
               and sum(x % 240 == 120 for x in grid) >= 6 for t,grid in zip(texture, grids))
    families = Counter(p['family_id'] for p in shared.get('phrase_harmony_plan', {}).get('phrases', ())
                       if p.get('family_id') for a,z in spans if p['start_tick'] <= a < p['end_tick'])

    def level(key):
        return round(median([w.get(key, 0.) for w in rows] or [0.]), 6)

    return dict(measures=[b['measure'] for b in group], full_bars=sum(b['full'] for b in group),
                start_tick=group[0]['start_tick'], end_tick=group[-1]['end_tick'],
                accompaniment_rms=level('accompaniment_rms'), harmonic_rms=level('harmonic_rms'),
                drum_rms=level('drum_rms'), drum_ratio=level('drum_ratio'),
                vocal_pitch=median(melody) if melody else None,
                vocal_density=round(len(melody)*480/sum(z-a for a,z in spans), 3),
                block_count=sum(t.get('kind') == 'block' for t in texture), texture_count=len(texture),
                sixteenth_flow=flow >= max(3, .75*len(texture)),
                syncopation=sum(840 in gs and 960 not in gs for gs in grids) / max(1,len(grids)),
                family=families.most_common(1)[0][0] if families else None)


def _energy(sections):
    # 开头约八小节作为主歌基线，使用中位数降低一次强鼓击的影响。
    opening = sections[:2] if len(sections) >= 4 else sections[:1]
    base = {k: median([s[k] for s in opening if s[k] is not None] or [0.])
            for k in ('accompaniment_rms','harmonic_rms','drum_rms','vocal_pitch','vocal_density')}
    block_share = sum(s['block_count'] for s in sections) / max(1,sum(s['texture_count'] for s in sections))
    drum_reference = median(sorted(s['drum_rms'] for s in sections)[-3:])
    seen = Counter()
    for i, s in enumerate(sections):
        for key in ('accompaniment','harmonic','drum'):
            s[key+'_lift_db'] = _db(s[key+'_rms'], base[key+'_rms'])
        lift = .6*s['accompaniment_lift_db'] + .4*s['harmonic_lift_db']
        pitch = (s['vocal_pitch'] or base['vocal_pitch']) - base['vocal_pitch'] if base['vocal_pitch'] else 0
        density = s['vocal_density'] - base['vocal_density']
        repeated = bool(s['family'] and seen[s['family']])
        seen[s['family']] += 1
        position = i/max(1,len(sections)-1)
        advance = min(1., position + .2*repeated)
        ratio = s['drum_ratio']
        drum = s['drum_rms']
        blocks = s['block_count']/max(1,s['texture_count'])
        # 分离鼓轨也会拾取木吉他拍击声。连续的柱式齐奏与鼓组进入一起支持扫弦。
        ensemble = (blocks >= .5 and block_share >= .35) or (
            not s['texture_count'] and ratio >= .35 and s['drum_lift_db'] >= 5)
        drive = drum >= max(.05,.6*drum_reference) and ratio >= .21 and (s['drum_lift_db'] >= 3 or ratio >= .38)
        voice = max(0., min(1., pitch/5 + .25*density))
        score = (.30*min(1., max(0., lift/6)) + .30*min(1., ratio/.38, drum/.08)
                 + .20*voice + .20*advance)
        high = bool(i and ensemble and drive and score >= .50 and
                    (lift >= 1.5 or (lift >= .5 and pitch >= 2) or
                     (ratio >= .4 and blocks >= .75 and pitch >= 1 and position >= .5)))
        level = 'high' if high else 'mid' if score >= .29 else 'low'
        role = ('final_chorus' if position >= .7 else 'chorus') if high else (
            'pre_chorus' if level == 'mid' and pitch >= 2 else 'verse')
        s.update(energy=level, energy_score=round(score,4), vocal_lift=pitch, density_lift=round(density,3),
                 progression=round(advance,3), repeated=repeated, form=role, strum_allowed=high,
                 dynamic=('f' if score >= .76 else 'mf') if high else ('mp' if level == 'mid' else 'p'))
    return dict(**base, block_share=round(block_share,4), loud_drum_rms=drum_reference)


def _choose(sections, meter, bpm, library):
    available = [p for p in library.values() if p.meter == meter and p.suitable(bpm, True)]
    normal = next(p.id for p in available if not p.strum)
    high = [s for s in sections if s['strum_allowed']]
    sweep = next(p.id for p in available if p.strum)
    if meter == '4/4':
        if bpm > 104 or high and median(s['drum_ratio'] for s in high) >= .55:
            sweep = 'D_STRUM_4_4_ROCK8'
        elif 68 <= bpm <= 108:
            sync = high and median(s['syncopation'] for s in high) >= .5
            sweep = 'D_STRUM_4_4_POP16_SYNC' if sync else 'D_STRUM_4_4_POP16_FULL'
    # 代价按完整演唱小节累计。相似乐句在相同能量层优先采用共同的目标型。
    choices = []
    votes = {}
    for s in sections:
        weights = {normal: 0.}
        if meter == '4/4':
            if bpm <= 74:
                weights['D_ARP_4_4_5321'] = .32 if s['energy']=='low' else -.6
            weights['D_ARP_4_4_PINCH_8'] = .54 if s['energy']=='mid' else -.55
            if bpm <= 74 and s['sixteenth_flow']:
                weights['D_ARP_4_4_BALLAD_16'] = .83
        if s['strum_allowed']:
            weights[sweep] = 1.7 + s['energy_score']
        if s['family']:
            votes.setdefault((s['family'],s['energy']),Counter())[max(weights,key=weights.get)] += 1
        choices.append(weights)
    # 状态为主型、累计长度（到四即饱和）、切换次数、已用主型集合。路径用于稳定打破同分。
    paths = {(None,0,0,frozenset()):(0.,())}
    limit = 3 if sum(s['full_bars'] for s in sections) >= 64 else 2
    for s, weights in zip(sections, choices):
        group = votes.get((s['family'],s['energy']), {})
        same = max(group,key=group.get) if sum(group.values()) > 1 else None
        step = {}
        for (old, run, count, used), (cost, path) in paths.items():
            for key, reward in weights.items():
                switch = old is not None and key != old
                new = used | {key}
                if switch and (run < 4 or count == 3) or len(new)>limit:
                    continue
                length = min(4, s['full_bars'] + (0 if switch else run))
                state = (key,length,count+int(switch),new)
                score = cost + 3.2*switch + (5. if len(new)==3 and key not in used else 0.)
                score -= reward*s['full_bars'] + .8*(same == key)
                candidate = (round(score,6),path+(key,))
                if state not in step or candidate < step[state]:
                    step[state] = candidate
        paths = step
    return min(value for (_,run,count,_),value in paths.items() if run==4 or not count)[1]


def plan_song(project, bars, library, digest):
    voice = project['accepted_vocal_project']
    timing = voice.get('timing', {})
    bpm = round(timing.get('steady_tempo_bpm') or timing.get('unrounded_tempo_bpm') or 90,3)
    meter = Counter(b['meter'] for b in bars).most_common(1)[0][0] if bars else None
    groups = list(_phrases(bars))
    sections = [_features(group, project['shared_analysis'], voice) for group in groups]
    baseline = _energy(sections) if sections else {}
    chosen = _choose(sections, meter, bpm, library) if sections else ()
    for i,(section, key, group) in enumerate(zip(sections, chosen, groups), 1):
        section.update(section=i, main_pattern=key)
        for b in group:
            local = for_meter(library[key], b['meter'], bpm, library)
            b.update(section=i, main_pattern=key, pattern_id=local.id, dynamic=section['dynamic'],
                     local_grip_fallback=False)
    return dict(version=VERSION, policy_version=POLICY_VERSION, config_digest=digest, bpm=bpm,
                primary_meter=meter, baseline=baseline, main_patterns=list(dict.fromkeys(chosen)),
                macro_switches=sum(a!=b for a,b in zip(chosen,chosen[1:])), sections=sections,
                bar_assignments=bars, strum_bar_count=0, arpeggio_bar_count=0, pinch_bar_count=0,
                local_fallback_bars=[], supplemental_fingers={})
