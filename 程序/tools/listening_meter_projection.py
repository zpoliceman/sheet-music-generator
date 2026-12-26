"""Project recording-bound listening decisions onto notation. Input performance is archived unchanged."""
from bisect import bisect_left, bisect_right
from copy import deepcopy
import hashlib
import json
from pathlib import Path

PPQ = 480
CONFIG = Path(__file__).resolve().parents[1] / 'config' / 'listening_meter_observations.json'


def grid_id(bars):
    data = [[b['start_tick'], round(b['start_seconds'], 4), b['meter']] for b in bars]
    return hashlib.sha256(json.dumps(data, separators=(',', ':')).encode()).hexdigest()


def mark_clock_evidence(bars, beats):
    """A closure beat supports timing a release, but provides no evidence for a new downbeat."""
    points = {round(b['seconds'], 5): b for b in beats}
    for bar in bars:
        b = points.get(round(bar['start_seconds'], 5), {})
        if b.get('purpose') == 'held_note_measure_closure_only':
            bar['boundary_basis'] = 'extrapolated_release'


def observed_end(bars, last_tick):
    stop = len(bars)
    while stop > 1 and bars[stop-1].get('boundary_basis') == 'extrapolated_release' and last_tick <= bars[stop-1]['start_tick']:
        stop -= 1
    return stop


def interpolate(value, xs, ys):
    i = max(0, min(len(xs)-2, bisect_right(xs, value)-1))
    return ys[i] + (value-xs[i]) * (ys[i+1]-ys[i]) / (xs[i+1]-xs[i])


def boundaries(bars, knots, origin, ops, last_tick):
    """Place anchors on their local pulse. Resume the original grid outside each reviewed interval."""
    starts = [b['start_tick'] for b in bars]
    seconds = [k['seconds'] for k in knots]
    ticks = [(k['quarter']-origin)*PPQ for k in knots]
    result = deepcopy(bars[:observed_end(bars, last_tick)])
    for op in ops:
        index = op['printed_bar'] - 1 + int(bars[0].get('pickup', False))
        row = result[index]
        if abs(row['start_seconds']-op['old_time']) > .125:
            raise ValueError('听审所依据的小节起点已改变，请重新定位此条答复。')
        kind = op['kind']
        if kind == 'phase':
            tick = round(interpolate(op['downbeat'], seconds, ticks) / PPQ)*PPQ
            delta = int(tick - starts[index])
            for target in result[index:]:
                new = starts[target['number']-1] + delta
                at = interpolate(new, ticks, seconds)
                if at > op['through']+.001:
                    break
                if target['meter'] != row['meter']:
                    raise ValueError('局部移拍遇到拍号变化，需要新的锚点。')
                target.update(start_tick=new, start_seconds=round(at, 5))
            continue
        if kind == 'anchor':
            # An expressive attack can fall between the original clock pulses.
            step = op.get('grid_ticks', PPQ)
            tick = op.get('performed_tick')
            if tick is None:
                tick = round(interpolate(op['downbeat'], seconds, ticks)/step)*step
            row.update(start_tick=tick, start_seconds=op['downbeat'])
        elif kind == 'terminal':
            result = result[:index+1]
            terminal = result[-1]
            terminal['end_tick'] = max(last_tick, terminal['start_tick']+PPQ)
            terminal['end_seconds'] = interpolate(terminal['end_tick'], ticks, seconds)
        else:
            raise ValueError('未知听审操作 '+kind)
        if op.get('text'):
            row['listening_expression'] = op['text']
        if op.get('meter'):
            row['meter'] = op['meter']
    for a,b in zip(result, result[1:]):
        a.update(end_tick=b['start_tick'], end_seconds=b['start_seconds'])
    if any(b['end_tick']<=b['start_tick'] or b['end_seconds']<=b['start_seconds'] for b in result):
        raise ValueError('听审产生了倒序或空小节。')
    return result


def phrase_transfers(vocal, decision):
    """Transfer confirmed accents only where text, sung intervals and phase agree locally."""
    from collections import Counter
    from itertools import groupby
    from statistics import median
    lines = [list(g) for _,g in groupby(vocal['lyrics']['characters'], key=lambda c:c['line_index'])]
    text = lambda line: ''.join(c['text'] for c in line)
    notes = {n['lyric_index']: n for n in vocal['quantized_notes'] if n.get('anchor')}
    bars = vocal['timing']['measure_timeline']
    starts = [b['start_tick'] for b in bars]
    sec = [k['seconds'] for k in vocal['timing']['knots']]
    ticks = [(k['quarter']-vocal['timing'].get('score_start_quarter',0))*PPQ for k in vocal['timing']['knots']]
    source = next((i for i,line in enumerate(lines) if line[0]['line_index']==decision['line']),None)
    if source is None:
        raise ValueError('听审唱句已无法定位。')
    offsets=decision['accents']
    first_offset, first_column = offsets[0]
    first_confirmed = lines[source+first_offset][first_column]['start_seconds']
    for i in range(len(lines)):
        if text(lines[i])!=text(lines[source]):
            continue
        pairs=[]
        for original,repeat in zip(lines[source:],lines[i:]):
            if text(original)!=text(repeat):break
            pairs.extend((a,b) for a,b in zip(original,repeat) if a.get('start_seconds') is not None and b.get('start_seconds') is not None and first_confirmed<=a['start_seconds']<=decision['through'])
        if len(pairs)<7:continue
        shifts=[b['start_seconds']-a['start_seconds'] for a,b in pairs]
        lag=median(shifts)
        if max(abs(d-lag) for d in shifts)>.17:continue
        pitches=[notes[b['index']]['pitch_midi']-notes[a['index']]['pitch_midi'] for a,b in pairs if a['index'] in notes and b['index'] in notes]
        if len(pitches)<5 or Counter(pitches).most_common(1)[0][1]<.5*len(pitches):continue
        anchors=[]
        for n,col in offsets:
            if i+n>=len(lines) or text(lines[i+n])!=text(lines[source+n]):break
            c=lines[i+n][col]
            note=notes.get(c['index'])
            if not note or c.get('start_seconds') is None:break
            t=note['start_tick']
            if t not in ticks or abs(interpolate(t,ticks,sec)-c['start_seconds'])>.16:break
            # Nearest notated bar start, including beats nearer the preceding downbeat at a half-bar tie.
            j=min(range(len(bars)),key=lambda k:abs(starts[k]-t))
            anchors.append((j,t-starts[j],interpolate(t,ticks,sec)))
        if len(anchors)!=len(offsets) or len(anchors)<2:continue
        j,delta,at=anchors[0]
        if not delta or any(k!=j+n or d!=delta for n,(k,d,_) in enumerate(anchors)):continue
        end=decision['through']+lag
        if i!=source and len(pairs)<len([(a,b) for line in lines[source:] for a,b in zip(line,line) if a.get('start_seconds') is not None and first_confirmed<=a['start_seconds']<=decision['through']]):
            end=min(end,max((c.get('end_seconds') or c['start_seconds']) for _,c in pairs))
        yield dict(kind='phase',printed_bar=j+1-int(bars[0].get('pickup',False)),old_time=bars[j]['start_seconds'],downbeat=at,through=max(end,anchors[-1][2]))


def project_score(project, registrations=None):
    """Operate on the printer's private JSON object only, never on the editable source file."""
    vocal = project['accepted_vocal_project']
    timing = vocal['timing']
    bars = timing.get('measure_timeline') or []
    revision = timing.get('listening_projection', {})
    if revision and revision.get('output_grid') == grid_id(bars):
        return False
    if not bars or vocal.get('reference_lyric_grid'):
        from reference_lyric_grid import apply_reference_grid
        return apply_reference_grid(project)
    if registrations is None:
        registrations = (json.loads(CONFIG.read_bytes()) if CONFIG.is_file() else {})
    record = registrations.get(vocal.get('inputs', {}).get('mix_audio_sha256'), {})
    # A v6 clock already includes the reviewed head and an explicit release
    # boundary. Keep its measure numbering in all three parts unless rebarred.
    if not record and vocal.get('source_clock_grouping', {}).get('joint_policy_version') == 6:
        return False
    if record and record['grid_sha256'] != grid_id(bars):
        raise ValueError('同一录音已换用不同拍轴，需按实际拍位重新对照已导出的听审。')
    g = project['arrangements']['guitar']
    ops = list(record.get('observations', []))
    for phrase in record.get('confirmed_phrase_accents', []):
        ops.extend(phrase_transfers(vocal, phrase))
    grouping = list(record.get('grouping', []))
    if record.get('compound_grouping'):
        from listening_meter_groups import compound_regions
        grouping.extend(compound_regions(bars,record['compound_grouping'],vocal.get('first_source_meter_correction',{}).get('listening_sections',[])))
    review=record.get('reviewed_bars')
    if not (ops or grouping or review) and not any(b.get('boundary_basis') for b in bars):
        return False
    use_edition=False
    if review and project.get('guitar_performance_edition'):
        from guitar_song_form import source_digest
        use_edition=project['guitar_performance_edition'].get('source')==source_digest(project)
    ceiling = record.get('last_attack')
    if ceiling:
        # User identified a final attack and release; retain the nearest existing attack group.
        notes = [n for n in g['notes'] if isinstance(n.get('source_attack_seconds'), (int,float))]
        near = min(notes, key=lambda n: abs(n['source_attack_seconds']-ceiling))
        if abs(near['source_attack_seconds']-ceiling) > .15 or any(n['start_seconds']>ceiling+.15 for n in vocal['quantized_notes']):
            raise ValueError('末次起音与现有演奏不一致，需要核对。')
        cutoff = near['start_tick']
        g['notes'] = [n for n in g['notes'] if n['start_tick']<=cutoff]
        g['attack_events'] = [n for n in g['attack_events'] if n['start_tick']<=cutoff]
    for i,op in enumerate(ops):
        if op.get('anchor_source')=='guitar':
            notes=[n for n in g['notes'] if isinstance(n.get('source_attack_seconds'),(int,float))]
            nearest=min(notes,key=lambda n:abs(n['source_attack_seconds']-op['downbeat']))
            if abs(nearest['source_attack_seconds']-op['downbeat'])>.15:
                raise ValueError('找不到与听审时间相符的吉他重音。')
            ops[i]=dict(op,performed_tick=nearest['start_tick'])
    last = max((n['end_tick'] for n in [*g['notes'], *vocal['quantized_notes']]), default=0)
    result = boundaries(bars,timing['knots'],timing.get('score_start_quarter',0),ops,last)
    if grouping:
        from listening_meter_groups import regroup_score
        result = regroup_score(project,result,grouping)
    moved_words={}
    if review:
        from listening_reviewed_bars import project_reviewed_bars
        result,moved_words=project_reviewed_bars(project,result,review,use_edition)
    if result == bars:
        return False
    for new, old in zip(result, bars):
        if (new['start_tick'], new['end_tick']) != (old['start_tick'], old['end_tick']):
            new['listening_rebarred'] = True
    from source_timing_revision import rebuild_events
    timing['measure_timeline'] = result
    project['shared_analysis']['timing']['measure_timeline'] = result
    if project.get('bar_boundary_revision'):
        project['bar_boundary_revision']['measure_timeline'] = result
    vocal['statistics'].update(measure_count=len(result), total_ticks=result[-1]['end_tick'])
    project['shared_analysis']['statistics']['measure_count'] = len(result)
    for segment in vocal.get('notation',{}).get('key_segments',[]):
        if 'start_tick' in segment:
            segment['start_measure'] = max(1,bisect_right([b['start_tick'] for b in result],segment['start_tick']))
    if record.get('word_heads'):
        from listening_reviews import align_reviewed_words
        align_reviewed_words(vocal,result,[{'word_heads':record['word_heads']}])
    old_events = vocal['events']
    rebuild_events(vocal, result)
    intact = {b['number'] for a,b in zip(bars,result) if a['start_tick']==b['start_tick'] and a['end_tick']==b['end_tick']}
    if grouping: intact = set()
    elif review:
        from collections import defaultdict
        def pitched_spans(events):
            spans=defaultdict(dict)
            for e in events:
                if e.get('pitch_midi') is None:continue
                key=(e.get('piece_id'),e['pitch_midi'],e.get('lyric_index'),bool(e.get('grace')))
                start=e['start_tick'];end=start+e['duration_ticks']
                prior=spans[e['measure']].get(key,(start,end))
                spans[e['measure']][key]=(min(start,prior[0]),max(end,prior[1]))
            return spans
        old_notes,new_notes=pitched_spans(old_events),pitched_spans(vocal['events'])
        intact={b['number'] for b in result if b['number'] in intact and not b.get('listening_rebarred')
                and old_notes[b['number']]==new_notes[b['number']]}
    vocal['events'] = sorted([e for e in old_events if e['measure'] in intact] +
                             [e for e in vocal['events'] if e['measure'] not in intact],
                             key=lambda e:(e['measure'],e['start_tick']))
    # Generated and archived event IDs use independent sequences; give their union unique IDs.
    for i,e in enumerate(vocal['events'],1):
        e['id']='review_print_'+str(i)
    for ci,piece in moved_words.items():
        head=next(n['start_tick'] for n in vocal['quantized_notes'] if n['id']==piece)
        for e in vocal['events']:
            if e.get('lyric_index')==ci and e['start_tick']<head:
                e['lyric_index']=None
                e.pop('lyric',None)
    from score_export import attach_lyrics
    vocal['lyric_mapping'] = attach_lyrics(vocal['events'], vocal['lyrics']['characters'])
    if vocal.get('tied_lyric_version') == 1:
        from source_timing_revision import place_syllables_on_tied_notes, SongClock
        vocal['lyric_continuation_placements'] = place_syllables_on_tied_notes(vocal['events'], vocal['lyrics']['characters'], SongClock(vocal).seconds)
    timing['listening_projection'] = {'input_grid':grid_id(bars), 'output_grid':grid_id(result)}
    if use_edition:
        project['guitar_performance_edition']['source']=source_digest(project)
    return True
