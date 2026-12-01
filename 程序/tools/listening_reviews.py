"""将用户听过的局部写法绑定到同一份录音；未审部分沿用原来的乐谱。"""
from bisect import bisect_left
from pathlib import Path
from score_export import PPQ, TempoMap, read_json


def for_recording(binding):
    digest = binding.get('sources', {}).get('mix', {}).get('sha256')
    if not digest:
        return {}
    path = Path(__file__).resolve().parents[1] / 'config/listening_reviews.json'
    table = read_json(path) if path.is_file() else {}
    return table.get(digest, {})


def reviewed_clock(clock, sections):
    original = clock['measure_timeline']
    boundaries = [row['start_seconds'] for row in original] + [original[-1]['end_seconds']]
    mapping = TempoMap(clock['knots'])
    times = [k['seconds'] for k in clock['knots']]

    def boundary(t):
        i = min(range(len(boundaries)), key=lambda j: abs(boundaries[j]-t))
        if abs(boundaries[i]-t) > .11:
            raise ValueError(f'听审位置 {t} 秒与本次来源小节不一致。')
        return i

    beat_anchors = {}
    rows = []
    def copy_base(first, end):
        for row in original[first:end]:
            rows.append((row['start_seconds'], row['end_seconds'], row['meter'],
                         row['end_tick']-row['start_tick'], row['pickup'], False))

    cursor = 0
    for section in sections:
        first, last = boundary(section['start']), boundary(section['end'])
        if not cursor <= first < last:
            raise ValueError('听审范围重叠或逆序。')
        copy_base(cursor, first)
        a, b = boundaries[first], boundaries[last]
        if 'bars' in section:
            bars = [list(r) for r in section['bars']]
            if abs(bars[0][0]-a) > .11:
                raise ValueError('听审首拍与范围开头不符。')
            bars[0][0] = a
        else:
            length, denominator = section['meter']
            pulses = [t for t in times if a <= t < b]
            bars = []
            for j in range(0, len(pulses), length):
                count = min(length,len(pulses)-j)
                if count!=length and count!=section.get('final_pulses'):
                    raise ValueError('本次来源拍数与听审分组不符。')
                bars.append([pulses[j],count,denominator])
        observed_bars = {float(sec):beats for sec,beats in section.get('performed_beats',{}).items()}
        for i, (start, n, d, *flags) in enumerate(bars):
            end = bars[i+1][0] if i+1 < len(bars) else b
            if end <= start:
                raise ValueError('人工首拍次序无效。')
            observed = observed_bars.pop(start,None)
            if observed is not None:
                if len(observed)!=n-1 or any(right<=left for left,right in zip([start,*observed],[*observed,end])):
                    raise ValueError('原声拍点必须按顺序落在本小节内部。')
                beat_anchors[start]=observed
            intro = flags==['intro']
            rows.append((start,end,[n,d],n*4*PPQ//d,intro,intro))
        if observed_bars:
            raise ValueError('原声拍点必须指明所属小节的起点。')
        cursor = last
    copy_base(cursor,len(original))
    timeline, knots, beats = [], [], []
    tick = 0
    for start,end,meter,length,pickup,intro in rows:
        if start in beat_anchors:
            for i,sec in enumerate([start,*beat_anchors[start]]):
                knots.append({'seconds':float(sec),'quarter':tick/PPQ+i*4/meter[1]})
        else:
            old_start,old_end = mapping.seconds_to_quarters(start),mapping.seconds_to_quarters(end)
            first = bisect_left(times,start+1e-7)
            for sec in [start,*times[first:bisect_left(times,end-1e-7)]]:
                fraction = (mapping.seconds_to_quarters(sec)-old_start)/(old_end-old_start)
                knots.append({'seconds':float(sec),'quarter':float((tick+fraction*length)/PPQ)})
        timeline.append(dict(number=len(timeline)+1,start_tick=tick,end_tick=tick+length,
            meter=list(meter),pickup=pickup,start_seconds=start,end_seconds=end,
            **({'unmetered_intro':True} if intro else {})))
        tick+=length
    knots.append({'seconds':rows[-1][1],'quarter':tick/PPQ})
    new_map=TempoMap(knots)
    for row in timeline:
        step=PPQ*4//row['meter'][1]
        for j,t in enumerate(range(row['start_tick'],row['end_tick'],step)):
            beats.append(dict(seconds=new_map.quarters_to_seconds(t/PPQ),
                beat=(j+1 if not row['pickup'] else 0)))
    return {**clock,'knots':knots,'measure_timeline':timeline,'beats':beats}


def align_reviewed_words(vocal, timeline, sections):
    notes=vocal['quantized_notes']
    chars=vocal['lyrics']['characters']
    for section in sections:
        for sec,word in section.get('word_heads',[]):
            owners=[c['index'] for c in chars if c['text']==word and c.get('start_seconds') is not None
                    and any(abs(t-sec)<.24 for t in [c['start_seconds'],*[ph['start_seconds'] for ph in c.get('phonemes',[]) if ph.get('role')=='nucleus']])]
            bar=next((m for m in timeline if abs(m['start_seconds']-sec)<.01),None)
            if len(owners)!=1 or bar is None:
                raise ValueError(f'录音 {sec} 秒的“{word}”未找到唯一的小节首拍。')
            ix=next(i for i,n in enumerate(notes) if n.get('lyric_index')==owners[0] and not n.get('grace'))
            note=notes[ix];tick=bar['start_tick']
            if tick>=note['end_tick'] or abs(tick-note['start_tick'])>PPQ//2:
                raise ValueError(f'原谱音符离确认的“{word}”太远。')
            note['start_tick']=tick
            for previous in reversed(notes[:ix]):
                if previous['end_tick']<=tick:break
                if previous.get('grace') and previous.get('lyric_index')==owners[0]:
                    previous.update(start_tick=tick,end_tick=tick)
                elif previous['start_tick']<tick:
                    previous['end_tick']=tick
                else:
                    raise ValueError('字头修订会覆盖前一个音符。')


def recover_vowel_note(analysis, verifier, char, start, end, notes):
    """只采用元音内连续而稳定的音高，同时用原唱与伴奏核对。"""
    from statistics import median
    from math import log2
    from source_joint_vocal import POLICY, waveform_check
    frames = [f for f in analysis['pitch_frames'] if start <= f['time_seconds'] < end]
    voiced = [69+12*log2(f['f0_hz']/440) for f in frames if f['f0_hz'] > 0]
    if not voiced or len(frames)<2:
        return
    pitch = round(median(voiced))
    step = frames[1]['time_seconds']-frames[0]['time_seconds']
    first = None
    for frame in [*frames, {'time_seconds':end,'f0_hz':0}]:
        t,hz=frame['time_seconds'],frame['f0_hz']
        if hz>0 and abs(69+12*log2(hz/440)-pitch)<=.55:
            first = t if first is None else first
            last = min(end,t+step)
            continue
        if first is None:
            continue
        a,b=first,last
        first=None
        if b-a<POLICY['minimum_observed_voiced_seconds'] or any(
                n['start_seconds']<b and n['end_seconds']>a for n in notes):
            continue
        core=dict(start_seconds=a,end_seconds=b,pitch_midi=pitch)
        evidence=waveform_check(verifier,core)
        if evidence['accepted']:
            identity=f"reviewed_vowel_{char['index']}"
            notes.append(dict(core,id=identity,source_note_id=identity,lyric_index=char['index'],
                line_index=char['line_index'],role='main',anchor=True,grace=False,source_pitch_midi=pitch,
                confidence=None,review_flags=['recovered_short_observed_nucleus'],recovery_provenance=evidence))
            return


def apply_reviewed_lyrics(vocal, reviews, binding=None):
    """只在同段原唱和同句歌词上采用听审记录。重测的元音只能配给实际唱到这里的音。"""
    chars = vocal['lyrics']['characters']
    notes = vocal['quantized_notes']
    cues = []
    verifier = None
    # 一句唱词跨过间奏移位时，先放开原处的字，让上一句拖长的尾音也能重新认领。
    for review in reviews:
        if not review.get('relocated'):
            continue
        first=review['first_index']
        span=chars[first:first+len(review['text'])]
        if ''.join(c['text'] for c in span)!=review['text'] or not span:
            continue
        line=''.join(c['text'] for c in chars if c['line_index']==span[0]['line_index'])
        if line!=review['line_text']:
            continue
        start,end=review['times'][0][0],review['times'][-1][1]
        owners={c['index'] for c in span}
        for note in notes:
            if note.get('lyric_index') in owners and (note['end_seconds']<=start or note['start_seconds']>=end):
                note.update(lyric_index=None,line_index=None,anchor=False)
    for review in reviews:
        first = review['first_index']
        text = review['text']
        count = 1 if review['mode']=='sustain' else len(text)
        span = chars[first:first+count]
        if ''.join(c['text'] for c in span) != text or not span or span[0]['index'] != first:
            continue
        if review.get('line_text') and ''.join(c['text'] for c in chars if c['line_index']==span[0]['line_index']) != review['line_text']:
            continue
        mode = review['mode']
        if mode == 'sustain':
            previous = chars[first-1] if first else None
            if (len(span)!=1 or not previous or previous['line_index']!=span[0]['line_index']
                    or previous['text'].casefold()!=span[0]['text'].casefold()):
                raise ValueError('延音必须跟在同一句的同一个唱词后面。')
            if not any(n.get('lyric_index')==first and not n.get('grace') for n in notes):
                span[0]['human_review'] = dict(confirmed_by='user',status='sustained_with_previous',
                                                source_character_index=previous['index'])
            continue
        if mode == 'omitted':
            omitted = {c['index'] for c in span}
            for char in span:
                char['human_review'] = {'confirmed_by':'user','status':'user_confirmed_elided','reason':review['reason']}
            for note in notes:
                if note.get('lyric_index') in omitted:
                    note.update(lyric_index=None,line_index=None,anchor=False)
            continue
        if mode not in ('sung','quiet','measured') or len(review['times']) != len(span):
            raise ValueError('听审字数与重新测得的发音时间不一致。')
        intervals = []
        for char, (start,end,vowel,release) in zip(span,review['times']):
            char.update(start_seconds=start,end_seconds=end,method='listening_review_local_alignment',
                        phonemes=[{'role':'nucleus','start_seconds':vowel,'end_seconds':release}])
            if mode=='quiet':
                cues.append({'id':f"reviewed_soft_{char['index']}",'text':char['text'],'character_index':char['index'],
                             'start_seconds':start,'end_seconds':end,'pitch_unspecified':True,
                             **({'label':review['label']} if review.get('label') else {}),
                             **({'approximate_position':True} if review.get('approximate') else {})})
            intervals.append((char,vowel,release))
        if mode=='quiet':
            # 新的音高识别若已经覆盖这个字，沿用它已写好的音。
            represented = {n.get('lyric_index') for n in notes if not n.get('grace')}
            cues = [c for c in cues if c['character_index'] not in represented]
            continue
        owners = {c['index'] for c in span}
        if mode=='measured':
            from word_note_alignment import expand_same_pitch, regions
            spans=[regions(c)[0] for c in span]
            expanded=[]
            for note in notes:
                if not note.get('grace') and note.get('lyric_index') in owners:
                    expanded.extend(expand_same_pitch([note],span,spans))
                else:
                    expanded.append(note)
            notes[:]=expanded
        for note in notes:
            if note.get('grace') or (note.get('lyric_index') is not None and note['lyric_index'] not in owners):
                continue
            a,b = note['start_seconds'],note['end_seconds']
            overlap,owner = max(((min(b,end)-max(a,start),char['index']) for char,start,end in intervals))
            if overlap >= .035:
                note.update(lyric_index=owner,line_index=chars[owner]['line_index'])
        found = {n.get('lyric_index') for n in notes if not n.get('grace')}
        if mode=='measured' and owners-found:
            from vocal_continuity import SourceVerifier
            from score_export import sha256
            if verifier is None:
                path=vocal['inputs']['notes_path']
                if sha256(path)!=vocal['inputs']['notes_sha256']:
                    raise ValueError('原唱音高文件与工程记录不一致。')
                analysis=read_json(path)
                verifier=SourceVerifier(binding,analysis)
            for char,a,b in intervals:
                if char['index'] in found:
                    continue
                recover_vowel_note(analysis,verifier,char,a,b,notes)
                if not any(n.get('lyric_index')==char['index'] and not n.get('grace') for n in notes):
                    cues.append(dict(id=f"reviewed_word_{char['index']}",text=char['text'],
                        character_index=char['index'],start_seconds=char['start_seconds'],end_seconds=char['end_seconds'],
                        pitch_unspecified=True,label='音高待定'))
            notes.sort(key=lambda n:(n['start_seconds'],n['id']))
            continue
        if not owners.issubset(found):
            raise ValueError('重新定位的唱字仍缺少可对应的音符：'+''.join(chars[i]['text'] for i in sorted(owners-found)))
    return cues

def map_reviewed_sustains(vocal):
    mapping = vocal['lyric_mapping']
    events_by_char = {r['character_index']:r['event_ids'] for r in mapping['mapping']}
    for char in vocal['lyrics']['characters']:
        review = char.get('human_review',{})
        i = char['index']
        if review.get('status')!='sustained_with_previous' or i not in mapping['unmapped_character_indices']:
            continue
        previous = review['source_character_index']
        if not events_by_char.get(previous):
            raise ValueError('前一个唱词没有实际音符，不能把这个字记为延音。')
        mapping['mapping'].append(dict(character_index=i,event_ids=[],sustained_from_character_index=previous,
                                       sustained_event_ids=list(events_by_char[previous])))
        mapping['unmapped_character_indices'].remove(i)
        mapping['mapped_characters']+=1
