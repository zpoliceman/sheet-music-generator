"""人声派生只在整音级决策。原始录音、本次认可的前驱和实际记谱分开保存。"""
from collections import defaultdict
from copy import deepcopy
from itertools import chain
from statistics import median
import numpy as np

from accompaniment_observations_v38 import US, check, sealed
from harmony_v2_guitar import _digest

KEY = 'vocal_cleanup_v38'
RULES = dict(version=2, weak_confidence=.48, weak_median=.42, relative_db=-22.,
             weak_independence_db=7.5, tonal_confidence=.35, independent_db=8.,
             impact_confidence=.22, impact_independence_db=4., low_semitones=2, impact_semitones=8,
             backing_db=-55., phrase_gap_us=420000, strong_db=-19., fade_ms=6)


def _protected(v):
    result = defaultdict(list)
    mapped = {i for r in v.get('lyric_mapping',{}).get('mapping',[]) for i in r.get('event_ids',[])}
    notes = v['quantized_notes']
    for r in chain(notes,v['events']):
        key = r.get('piece_id',r.get('id'))
        if r.get('lyric_index') is not None or r.get('lyric') or r.get('id') in mapped:
            result[key].append('lyric')
        if r.get('anchor_id'):
            result[r['anchor_id']].append('grace_anchor')
        if r.get('grace') or r.get('slurs') or r.get('tuplet'):
            result[key].append('ornament')
        if any(r.get(k) for k in ('manual','manual_locked','locked','user_locked','manual_revision',
                                   'reviewed','confirmed','word_review','confirmed_word','lyric_evidence',
                                   'manual_correction','word_evidence','reviewed_pitch','listening_revision',
                                   'confirmed_sung_review','review','word_correction','user_edited',
                                   'time_only_head_correction','review_id','manual_edit','grace_anchor')):
            result[key].append('reviewed')
    for k in ('manual_note_ids','confirmed_note_ids','locked_note_ids'):
        for ident in v.get(k,()):
            result[ident].append('reviewed')
    # 一个源音可先拆为多段再跨小节延音。任一段归词或人工确认就保留整链。
    # 同音延音跨 piece_id 时也沿有词或人工确认的一侧保护。
    tied = []
    for event in v['events']:
        if event.get('grace'):
            continue
        if 'stop' not in event.get('ties',()):
            tied = []
        tied.append(event.get('piece_id'))
        if 'start' not in event.get('ties',()) and len(tied)>1 and any(result[k] for k in tied):
            for k in tied:
                result[k].append('tie_chain')
    protected_sources = {n['source_note_id'] for n in notes if n.get('source_note_id') and result[n['id']]}
    for n in notes:
        if n.get('source_note_id') in protected_sources:
            result[n['id']].append('source_chain')
    return result


def classify(vocal, measurements):
    protected = _protected(vocal)
    lyric_floor = min((n['pitch_midi'] for n in vocal['quantized_notes']
                       if n.get('lyric_index') is not None and n.get('pitch_midi') is not None
                       and not n.get('grace')),default=None)
    phrases = []
    for n in sorted(vocal['quantized_notes'],key=lambda n:n['start_seconds']):
        ident = n['id']
        m = measurements[ident]
        if (m['start_us'],m['end_us'])!=(round(n['start_seconds']*US),round(n['end_seconds']*US)):
            raise ValueError('清理测量对应的原始音符区间已变化')
        if not phrases or m['start_us']-phrases[-1][-1]['end_us']>RULES['phrase_gap_us']:
            phrases.append([])
        phrases[-1].append(dict(**m,id=ident,confidence=n.get('confidence'),pitch=n.get('pitch_midi'),
                                stable_pitch=(n.get('independent_pitch_support') or 0)>=.7
                                             and (n.get('stable_duration_seconds') or 0)>=.25,
                                protections=sorted(set(protected[ident]))))
    for index,phrase in enumerate(phrases):
        # 相邻的真实唱音可以保护低置信过渡音。低频冲击本身不能充当有调人声。
        def strong(r):
            return (r['relative_db'] is not None and r['relative_db']>=RULES['strong_db']
                    and r['voice_db'] is not None and r['voice_db']>-58 and (
                        (r['confidence'] or 0)>=RULES['tonal_confidence'] or
                        r['independence_db'] is not None and r['independence_db']>=RULES['independent_db']))
        anchors = [i for i,r in enumerate(phrase) if strong(r)]
        def stat(field,fn=median):
            values = [r[field] for r in phrase]
            return fn(values) if None not in values else None
        maximum = stat('confidence',max)
        middle = stat('confidence')
        independence = stat('independence_db')
        relative = stat('relative_db')
        # 合奏与人声同音时，保留歌手音域内有独立稳定音高的乐句。
        stable = lyric_floor is not None and any(r['stable_pitch'] and r['pitch'] is not None
                and r['pitch']>=lyric_floor and r['independence_db'] is not None
                and r['independence_db']>=4 for r in phrase)
        weak = (not stable and not anchors and not any(r['protections'] for r in phrase)
                and maximum is not None and maximum<RULES['weak_confidence']
                and middle<RULES['weak_median'] and independence is not None
                and independence<RULES['weak_independence_db'])
        for i,r in enumerate(phrase):
            db,independent,pitch = r['relative_db'],r['independence_db'],r['pitch']
            below = lyric_floor-pitch if lyric_floor is not None and pitch is not None else None
            support = sum(abs(j-i)<=2 for j in anchors)>=2
            reason = None
            if (weak and pitch is not None and db is not None and r['backing_db'] is not None
                    and r['backing_db']>RULES['backing_db'] and independent<RULES['weak_independence_db']):
                low = below is not None and below>=RULES['low_semitones']
                if (r['confidence']<RULES['impact_confidence'] and independent<RULES['impact_independence_db']
                        and low and below>=RULES['impact_semitones']):
                    reason = 'low_register_impact'
                elif db<RULES['relative_db'] and (below is not None or r['leak_refs']):
                    reason = 'backing_dominant'
                elif (low and len(phrase)>1 and db<RULES['strong_db'] and relative is not None
                      and relative<RULES['relative_db'] and r['confidence']<RULES['impact_confidence']):
                    reason = 'low_register_phrase'
            if stable and 'lyric' not in r['protections']:
                r['protections'].append('stable_phrase')
            if 'lyric' in r['protections']:
                kind = 'lyric_vocal'
            elif reason:
                kind = 'bleed_ghost'
            elif i in anchors or support or (independent is not None and independent>=RULES['independent_db']
                                             and db is not None and db>-29):
                kind = 'wordless_vocal'
                r['protections'].append('phrase' if support else 'vocal_energy')
            elif r['protections']:
                kind = 'uncertain'
            elif (r['end_us']-r['start_us']<=350000 and (r['confidence'] or 0)>=.6
                  and db is not None and db<-22):
                kind = 'short_breath'
            else:
                kind = 'uncertain'
            r.update(kind=kind,phrase=index,phrase_support=support,strong=i in anchors,
                     lyric_floor=lyric_floor,below_floor=below,bleed_reason=reason,
                     phrase_stats=dict(max_confidence=maximum,median_confidence=middle,
                                       median_independence_db=independence,median_relative_db=relative))
            yield r


def _rebuild(v,removed):
    from source_timing_revision import rebuild_events
    notes = v['quantized_notes'] = [n for n in v['quantized_notes'] if n['id'] not in removed]
    affected = {r['measure'] for r in v['events'] if r.get('piece_id') in removed}
    bars = [b for b in v['timing']['measure_timeline'] if b['number'] in affected]
    # 只取重切后的休止。原事件编号和歌词锚点、连音线及跨线延音原样保留。
    scratch = dict(v,tied_lyric_version=None)
    rebuild_events(scratch,bars)
    kept = [r for r in v['events'] if r['measure'] not in affected or
            (r.get('piece_id') is not None and r['piece_id'] not in removed)]
    for r in scratch['events']:
        if r.get('piece_id') is None:
            kept.append(dict(r,id=f"v38_rest_{r['measure']}_{r['start_tick']}"))
    v['events'] = sorted(kept,key=lambda r:(r['start_tick'],not r.get('grace')))
    present = {r['id'] for r in kept}
    if any(set(row['event_ids'])-present for row in v['lyric_mapping']['mapping']):
        raise ValueError('原歌词映射发生变化')
    stats = v['statistics']
    stats.update(lyric_split_pieces=len(notes),main_notes=sum(n.get('role')=='main' for n in notes),
                 turn_notes=sum(n.get('role')=='turn' for n in notes),
                 classified_grace_notes=sum(bool(n.get('grace')) for n in notes),
                 grace_notes_from_collapsed_grid=sum(bool(n.get('collapsed_to_grace')) for n in notes))
    for k,value in [('note_count',len(notes)),('event_count',len(kept)),('quantized_notes',len(notes))]:
        if k in stats:
            stats[k] = value


def _mutes(rows):
    protected = [r for r in rows if r['kind']!='bleed_ghost']
    spans = []
    for r in rows:
        if r['kind']!='bleed_ghost':
            continue
        intervals = [(r['start_us'],r['end_us'])]
        for p in protected:
            a,z = p['start_us'],p['end_us']
            intervals = [(l,h) for x,y in intervals for l,h in ((x,min(y,a)),(max(x,z),y)) if l<h]
        for a,z in intervals:
            if spans and a<=spans[-1][1]:
                spans[-1][1] = max(spans[-1][1],z)
            else:
                spans.append([a,z])
    return spans


def music(vocal, occurrences=None):
    """按实际遍次展开人声事件，检查同音延音后合并，保留每次换字的位置。"""
    events = vocal['events']
    if occurrences is not None:
        events = [dict(e,start_tick=e['start_tick']+shift) for a,z,shift in occurrences
                  for e in vocal['events'] if a<=e['start_tick']<z]
    result, pending = [], None
    for r in events:
        if r['pitch_midi'] is None:
            continue
        t, pitch, ties = r['start_tick'],r['pitch_midi'],r.get('ties',())
        lyric = r.get('lyric_index')
        mapped = (r.get('lyric') or {}).get('character_index',lyric)
        if 'stop' in ties:
            if not pending or (pending['end_tick'],pending['pitch'])!=(t,pitch):
                raise ValueError('人声同音延音起止不符')
            row = pending
        else:
            if pending and not r.get('grace'):
                raise ValueError('人声延音缺少后半段')
            row = dict(start_tick=t,pitch=pitch,grace=bool(r.get('grace')),lyrics=[],ties=[])
            result.append(row)
        if 'start' in ties:
            row['ties'].append(t+r['duration_ticks'])
        if not row['lyrics'] or row['lyrics'][-1][1:]!=[lyric,mapped]:
            row['lyrics'].append([t,lyric,mapped])
        row['end_tick'] = t+r['duration_ticks']
        if not row['grace']:
            pending = row if 'start' in ties else None
    if pending:
        raise ValueError('人声延音未闭合')
    return dict(notes=result,cues=vocal.get('unpitched_lyric_cues',[]))


def verify_music(original, *voices):
    expected = music(original)
    for voice in voices:
        actual = music(voice)
        if actual!=expected:
            raise ValueError('三谱人声音高、时值、倚音、延音或歌词归属不同')
    digest = _digest(expected)
    if KEY in original and digest!=original[KEY]['record']['music_digest']:
        raise ValueError('人声音乐内容与协议 5 不符')
    return digest


def verify_route(vocal, plan):
    """逐遍取出实际歌唱小节。吉他共用首遍指型时，歌词与音高仍按本遍取出。"""
    bars = plan['actual_measure_timeline']
    order = [i for occurrence in plan['route']
             for i in range(occurrence['first'],occurrence['last']+1)]
    if order!=list(range(1,len(bars)+1)):
        raise ValueError('反复人声没有按源时间顺序完整展开')
    by_measure = defaultdict(list)
    for r in vocal['events']:
        by_measure[r['measure']].append(r)
    events = []
    for i in order:
        b = bars[i-1]
        for event in by_measure[b.get('vocal_measure',b['number'])]:
            if not b['start_tick']<=event['start_tick']<b['end_tick']:
                raise ValueError('反复人声音符不在本遍小节')
            events.append(event)
    return verify_music(vocal,dict(vocal,events=events))


def derive(original, measurements, sources, input_digest=None):
    if KEY in original:
        raise ValueError('禁止嵌套人声清理')
    v = deepcopy(original)
    rows = list(classify(original,measurements))
    removed = [r['id'] for r in rows if r['kind']=='bleed_ghost']
    if removed:
        _rebuild(v,set(removed))
    record = sealed(rules=dict(RULES),source_bindings=sources,input_binding_digest=input_digest,before=_digest(original),after=_digest(v),
                    measurements=measurements,decisions=rows,removed=removed,mute_us=_mutes(rows),
                    music_digest=_digest(music(v)))
    v[KEY] = dict(record=record,predecessor=deepcopy(original))
    return v


def predecessor(vocal, sources=None):
    if KEY not in vocal:
        return vocal
    original,record = vocal[KEY]['predecessor'],vocal[KEY]['record']
    check(record)
    if (sources is not None and sources!=record['source_bindings'] or
            derive(original,record['measurements'],record['source_bindings'],record.get('input_binding_digest'))!=vocal):
        raise ValueError('人声派生与清理记录或前驱不符')
    return original


def audition(samples, rate, origin, vocal):
    if KEY not in vocal:
        return samples
    record = vocal[KEY]['record']
    check(record)
    result = samples.copy()
    for a,z in record['mute_us']:
        i,j = max(0,round((a/US-origin)*rate)),min(len(result),round((z/US-origin)*rate))
        if i>=j:
            continue
        length = min((j-i)//2,round(rate*RULES['fade_ms']/1000))
        result[i+length:j-length] = 0
        if length:
            fade = np.linspace(1,0,length).reshape((length,)+(1,)*(samples.ndim-1))
            result[i:i+length] *= fade
            result[j-length:j] *= fade[::-1]
    return result
