"""Apply a transcribed lyric-and-beat grid to the matching recording's print copy."""
import json
from collections import defaultdict
from pathlib import Path
from statistics import median
from accompaniment_analysis import SongClock
from guitar_song_form import source_digest
from guitar_variable_repeat import measure_timeline
from source_timing_revision import rebuild_events

SOURCE=Path(__file__).with_name('reference_scores')/'lyric_beats.json'


def apply_reference_grid(project):
    v=project['accepted_vocal_project']
    if not SOURCE.is_file():return False
    record=json.loads(SOURCE.read_bytes()).get(v.get('inputs',{}).get('mix_audio_sha256'))
    if not record or v.get('reference_lyric_grid')==record['reference']:return False
    chars=v['lyrics']['characters']
    if ''.join(c['text'] for c in chars)!=''.join(text for _,text,_ in record['rows']):
        raise ValueError('参考歌词与此版录音不对应')
    bars=measure_timeline(project)
    heads={e['lyric']['character_index']:e['start_tick'] for e in v['events'] if e.get('lyric',{}).get('text')}
    timing=v['timing']; clock=SongClock(v)
    beat_seconds=clock.seconds(480)-clock.seconds(0)
    old=[0]; new=[0]; seconds=defaultdict(list)
    for number,text,offsets in record['rows']:
        assert len(text)==len(offsets)
        bar=bars[number-1+record['opening_bar_index']]
        for char,offset in zip(text,offsets):
            idx=len(old)-1
            old.append(heads[idx])
            new.append(bar['start_tick']+round(offset*16)*30)
            seconds[bar['start_tick']].append(chars[idx]['start_seconds']-offset*beat_seconds)
    end=bars[-1]['end_tick']
    old.append(end);new.append(end)
    notes=v['quantized_notes']
    points=sorted({n[k] for n in notes for k in ('start_tick','end_tick')})
    mapping={}
    for a,b,x,y in zip(old,old[1:],new,new[1:]):
        mid=[t for t in points if a<t<b]
        if not (a<b and y-x>=30*(len(mid)+1)):
            raise ValueError(f'参考拍位间容不下现有唱音 {a}–{b}')
        position=x
        for i,t in enumerate(mid):
            proposed=x+round((t-a)/(b-a)*(y-x)/30)*30
            position=min(y-30*(len(mid)-i),max(position+30,proposed))
            mapping[t]=position
        mapping[a]=x
        mapping[b]=y
    form=project.get('guitar_performance_edition')
    bound=form and form.get('source')==source_digest(project)
    # Use all measured syllables in each reference bar to estimate its actual downbeat.
    # Keep intro and tail elapsed time anchored to the recording, including the instrumental return.
    anchors={0:clock.seconds(0),end:clock.seconds(end)}
    anchors.update({t:median(obs) for t,obs in seconds.items()})
    knots=[dict(quarter=t/480+timing['score_start_quarter'],seconds=s) for t,s in sorted(anchors.items())]
    if any(a['seconds']>=b['seconds'] for a,b in zip(knots,knots[1:])):
        raise ValueError('原声中的唱句顺序与参考小节不一致')
    timing['knots']=knots
    clock=SongClock(v)
    for n in notes:
        for k in ('start','end'):
            t=mapping[n[k+'_tick']]
            n[k+'_tick']=t
            n['playback_'+k+'_tick']=t
            n['quantized_'+k+'_seconds']=clock.seconds(t)
            n[k+'_error_seconds']=abs(clock.seconds(t)-n[k+'_seconds'])
    for number in record.get('carry_into_bar',[]):
        bar=bars[number-1+record['opening_bar_index']]
        t=bar['start_tick']
        after=next((q for q in new if q>t),None)
        if after is None:continue
        # The printed tie sustains the existing final pitch into the downbeat.
        sounding=[n for n in notes if n['start_tick']<after and not n.get('grace')]
        if sounding:
            last=max(sounding,key=lambda n:n['end_tick'])
            if t-120<=last['end_tick']<after and after-last['end_tick']<=240:
                last['end_tick']=last['playback_end_tick']=after
                last['quantized_end_seconds']=clock.seconds(after)
                last['end_error_seconds']=abs(clock.seconds(after)-last['end_seconds'])
    for b in bars:
        for k in ('start','end'):b[k+'_seconds']=clock.seconds(b[k+'_tick'])
    timing['measure_timeline']=bars
    project['shared_analysis']['timing'].update(knots=knots,measure_timeline=bars)
    if project.get('bar_boundary_revision'):
        project['bar_boundary_revision']['measure_timeline']=bars
    rebuild_events(v,bars)
    printed={e['lyric']['character_index']:e['start_tick'] for e in v['events'] if e.get('lyric',{}).get('text')}
    if [printed.get(i) for i in range(len(chars))]!=new[1:-1]:
        raise ValueError('重排后有唱字没有落到参考谱指定的音头')
    v['reference_lyric_grid']=record['reference']
    if bound:form['source']=source_digest(project)
    return True
