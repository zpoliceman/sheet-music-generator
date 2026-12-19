"""从已核过拍序的工程编出可按反复路线演奏的版本，保留原编配供右手编辑。"""
from collections import Counter
from pathlib import Path
import json
import os
import sys

from accompaniment_arrange import TUNING
from accompaniment_analysis import CHORD_TYPES
from guitar_capo import capo_at
from guitar_song_form import long_sections,reading_blocks,source_digest
from guitar_stage_grips import choose,revoice,picking
from guitar_variable_repeat import measure_timeline


def _arranged_bar_indices(guitar, bars):
    """Map arranged vocal sections to current bars by tick span so rebarring cannot drift indices."""
    plan = guitar.get('default_right_hand_plan') or {}
    if plan.get('version') == 2:
        return {b['measure']-1 for b in plan['bar_assignments']}
    sp = guitar.get('section_patterns') or {}
    spans = [(s['start_tick'], s['end_tick']) for s in sp.get('sections', ())
             if s.get('arranged_measures') and s.get('start_tick') is not None and s.get('end_tick') is not None]
    if spans:
        allowed = set()
        for i, b in enumerate(bars):
            dur = b['end_tick'] - b['start_tick']
            if dur <= 0:
                continue
            if any(max(0, min(b['end_tick'], z) - max(b['start_tick'], a)) >= 0.75 * dur for a, z in spans):
                allowed.add(i)
        return allowed
    return {n - 1 for n in sp.get('arranged_measures', []) if 1 <= n <= len(bars)}


def build(project, candidate_groups=()):
    voice=project.get('accepted_vocal_project',{});guitar=project.get('arrangements',{}).get('guitar',{})
    shared=project.get('shared_analysis',{});windows=shared.get('harmony_windows',[])
    if (not guitar or not windows or not voice.get('lyrics',{}).get('characters')
            or not voice.get('events') or any(len(w.get('harmonic_mid_chroma',[]))!=12 for w in windows)):return None
    # 手选右手的版本按用户实际保存的弦序打印。单处听审也优先保留。
    if guitar.get('selected_pattern_actions') or project.get('right_hand_selection'):return None
    gs=guitar.get('readable_harmony') or shared.get('arranged_harmony') or shared.get('harmony',[])
    bars=measure_timeline(project)
    if not bars:return None
    allowed=_arranged_bar_indices(guitar,bars)
    if not allowed:return None
    capos=[capo_at(guitar,b['start_tick']) for b in bars]
    materials=[]; profiles=[]; editable=set()
    for i,b in enumerate(bars):
        a,z=b['start_tick'],b['end_tick']
        ns=sorted((n for n in guitar['notes'] if a<=n['start_tick']<z),key=lambda n:n['start_tick'])
        hs=[h for h in gs if h['start_tick']<z and a<h['end_tick']]
        ws=[w for w in windows if w['start_tick']<z and a<w['end_tick']]
        materials.append((ns,hs,ws))
        profiles.append([sum(w['harmonic_mid_chroma'][k] for w in ws) for k in range(12)])
        if (i in allowed and ns and ws and hs and capos[i]==capo_at(guitar,z-1)
                and all(n.get('role') in ('harmony','bass') and not n.get('source_melody_id')
                        and n['end_tick']<=z and n.get('section')=='vocal' for n in ns)
                and not any(n['start_tick']<a<n['end_tick'] for n in guitar['notes'])):
            editable.add(i)
    if not editable:return None
    groups=long_sections(project,bars,editable,profiles,capos)
    if groups or project.get('harmony_v2') or guitar.get('default_pattern_actions'):
        from frozen_phrase_reading import performance_material, _printed_keys
        from shared_original_picking import original_measures, apply_first_pass
        measures=original_measures(project,bars,materials,capos,editable)
        from guitar_performance_actions import performance_layers, display_layers
        actions,techniques = performance_layers(guitar)
        for m,b in zip(measures,bars):
            gestures,links = display_layers(actions,techniques,b['start_tick'],b['end_tick'])
            if gestures:
                m['actions'] = gestures
            if links:
                m['techniques'] = links
        groups=[*groups,*candidate_groups]
        material=performance_material(project,bars) if project.get('harmony_v2') else None
        keys=_printed_keys(project,bars) if material else None
        printable,changes,releases=apply_first_pass(measures,bars,groups,material,keys)
        blocks,route=reading_blocks(len(bars),printable)
        form=dict(version=1,source=source_digest(project),groups=printable,picking_sections=groups,
                  blocks=blocks,route=route,measures=measures,shared_original_picking=2,
                  write_repeated_bars=True,changes=changes,boundary_releases=releases)
        if project.get('harmony_v2'):
            form['reconciled_harmony_digest']=project['harmony_v2']['digest']
        verify_strings(form,bars,guitar)
        return form
    if guitar.get('applied_picking_reviews'):
        return None
    blocks,route=reading_blocks(len(bars),groups)
    measures=[None]*len(bars)
    for block in blocks:
        for offset in range(block['length']):
            ids=[s+offset for s in block['starts']]
            first=ids[0];b=bars[first];start=b['start_tick'];duration=b['end_tick']-start
            shared_bar=len(ids)>1
            # 同段用同一拍型。单独的小节保留原有换和弦位置；器乐段绝不重做拨弦。
            cuts={0,duration}
            if not shared_bar:
                cuts.update(h['start_tick']-start for h in materials[first][1] if start<h['start_tick']<start+duration)
            allgrips=[];sounding=[]
            for lo,hi in zip(sorted(cuts),sorted(cuts)[1:]):
                hs=[];ws=[];pcs=Counter()
                for i in ids:
                    ns,chords,obs=materials[i];a=bars[i]['start_tick']
                    hs.extend(h for h in chords if h['start_tick']<a+hi and a+lo<h['end_tick'])
                    ws.extend(w for w in obs if w['start_tick']<a+hi and a+lo<w['end_tick'])
                    pcs.update(n['pitch_midi']%12 for n in ns if a+lo<=n['start_tick']<a+hi)
                grip=choose(hs,ws,capos[first],pcs,first not in editable,shared_bar)
                ns=[n for n in materials[first][0] if start+lo<=n['start_tick']<start+hi]
                if grip and not any(h.get('name')!='N.C.' for h in hs):grip=None
                if grip and (not allgrips or allgrips[-1]['grip']!=grip):
                    allgrips.append(dict(at=lo,grip=grip))
                played=ns
                if first in editable and grip:
                    keep=not shared_bar and any(h.get('root_pc')==grip['root'] and
                            (h.get('quality')==grip['quality'] or h.get('quality') in ('madd9','add9','6','m6'))
                            for h in hs)
                    played=revoice(ns,grip) if keep else None
                    if played is None:
                        played=[]
                        if shared_bar:
                            # 用一个共同的右手型弹各遍，避免某一遍的碎音变成三遍的指令。
                            step=min(240,1920//b['meter'][1])
                            ns=[dict(start_tick=t,end_tick=min(t+step,start+hi),role='bass' if t==start+lo else 'harmony',
                                     velocity=88 if t==start+lo else 74) for t in range(start+lo,start+hi,step)]
                        for j,n in enumerate(ns):
                            low=n['role']=='bass'
                            string,fret=picking(grip,low,j)
                            played.append({**n,'string':string,'fret':fret,'pitch_midi':TUNING[string]+fret+capos[first]})
                        # 同拍和延音需要更多弦时，保留原演奏；指型以外的音会印出品数。
                        if any(m['string']==n['string'] and m['end_tick']>n['start_tick'] for k,n in enumerate(played) for m in played[:k]):
                            if shared_bar:
                                return None
                            played=ns
                sounding.extend(dict(at=n['start_tick']-start,length=n['end_tick']-n['start_tick'],string=int(n['string']),
                                     fret=n['fret'],pitch=n['pitch_midi'],velocity=n.get('velocity',80)) for n in played)
            for i in ids:
                measures[i]=dict(notes=sounding,grips=allgrips,editable=i in editable)
    # 读回演奏音：指型标签永远不能代替弦品、音高和持续时值的验证。
    form=dict(version=1,source=source_digest(project),groups=groups,blocks=blocks,route=route,
              measures=measures,write_repeated_bars=True)
    verify_strings(form,bars,guitar)
    return form


def verify_strings(form,bars,guitar):
    ringing={}
    for i,m in enumerate(form['measures']):
        a=bars[i]['start_tick']
        for n in sorted(m['notes'],key=lambda r:r['at']):
            s=n['string'];t=a+n['at']
            if n['pitch']!=TUNING[s]+capo_at(guitar,t)+n['fret'] or n['length']<=0:
                raise ValueError('弹唱谱弦品与音高不符')
            if ringing.get(s,0)>t:
                raise ValueError(f'第{i+1}小节同弦延音冲突')
            ringing[s]=t+n['length']


def expanded_notes(form,bars):
    for i,m in enumerate(form['measures']):
        for n in m['notes']:
            t=bars[i]['start_tick']+n['at']
            yield dict(start_tick=t,end_tick=t+n['length'],pitch_midi=n['pitch'],string=n['string'],
                       fret=n['fret'],velocity=n['velocity'],role='harmony')


def coverage(form):
    windows=[];prior=None
    for i,m in enumerate(form['measures']):
        if not m['editable']:
            prior=None
            continue
        for j,h in enumerate(m['grips']):
            grip=h['grip']; stop=m['grips'][j+1]['at'] if j+1<len(m['grips']) else float('inf')
            if prior!=grip:
                windows.append(dict(first=i+1,last=i+1,name=grip['name'],heard=set(),
                                    required={(grip['root']+v)%12 for v in CHORD_TYPES[grip['quality']]}|{grip['bass']}))
            w=windows[-1];w['last']=i+1
            w['heard'].update(n['pitch']%12 for n in m['notes'] if h['at']<=n['at']<stop)
            prior=grip
    return [dict(first=w['first'],last=w['last'],name=w['name'],missing=sorted(w['required']-w['heard'])) for w in windows]


def install(score):
    from accompaniment_export import write_midi,validate_midi
    from accompaniment_vocal_playback import align_samples,write_singing_preview
    from export_timing_revision import write_meter_events
    import soundfile as sf
    path=Path(score)/'project.json'
    project=json.loads(path.read_bytes())
    if 'saved' in path.parts:return False
    form=build(project)
    if not form:return False
    from guitar_pop_arrangement import arrange
    project['guitar_performance_edition']=form
    arrange(project,performance_only=True)
    guitar = project['arrangements']['guitar']
    voice = project['accepted_vocal_project']
    from score_audio_delivery import delivery_parts, validate_delivery_midi, guitar_buffer
    from accompaniment_analysis import SongClock
    track, voice, bars = delivery_parts(project)
    folder=path.parent/'guitar/弹唱反复'
    folder.mkdir(exist_ok=True)
    midi=folder/'弹唱反复.mid'
    write_midi(midi,track,voice)
    write_meter_events(midi,measure_timeline(project))
    if not validate_midi(midi,track,voice)['valid']:
        raise ValueError('反复谱按原曲顺序展开后，MIDI 的音与谱不一致')
    preview=folder/'preview.wav'
    import math
    validate_delivery_midi(midi, track, voice, bars)
    clock = SongClock(voice)
    origin = clock.audio_origin_seconds
    frames = math.ceil((clock.seconds(clock.total_ticks)-origin)*22050)
    rests = guitar.get('instrumental_arrangement_v2', {}).get('rest_intervals', guitar.get('rest_intervals', ()))
    sf.write(preview, guitar_buffer(track['notes'], clock, frames, rests, 22050, origin), 22050)
    audio = {'origin_song_seconds':origin}
    original=path.parent/'audio/original_vocals.wav'
    if original.is_file() and (original.parent/'vocal_alignment.json').is_file():
        voice,rate=sf.read(original,always_2d=True,dtype='float32')
        samples,sr=sf.read(preview,always_2d=True,dtype='float32')
        aligned,_=align_samples(samples,sr,rate,audio['origin_song_seconds'],len(voice))
        sf.write(preview,aligned,rate,subtype='PCM_16')
        write_singing_preview(folder,preview,voice,json.loads((original.parent/'vocal_alignment.json').read_bytes()))
    project['guitar_performance_edition']=form
    checked=coverage(form)
    form['coverage']=checked
    missing=[w for w in checked if w['missing']]
    lines=['弹唱反复谱 · 右手实音检查','',f'按实际演奏顺序检查了 {len(checked)} 段唱段和弦，其中 {len(missing)} 段没有拨齐和弦里的音。',
           '前奏、间奏的和弦图只提示左手起手位置，实际拨弦照六线谱。','']
    from guitar_stage_grips import NAMES
    for w in missing:
        lines.append(f'第 {w["first"]}–{w["last"]} 小节　{w["name"]}　按这段弦序未拨到的实音：'+ '、'.join(NAMES[n] for n in w['missing']))
    (folder/'和弦实际发声待校对.txt').write_text('\n'.join(lines)+'\n','utf8')
    write_performance_page(folder,project,form)
    index=path.parent/'index.html'
    if index.is_file():
        page=index.read_text('utf8')
        link='<p><a href="guitar/弹唱反复/弹唱谱.html">打开弹唱反复谱，按演奏顺序听吉他和原唱</a></p>'
        if link not in page and '<body>' in page:index.write_text(page.replace('<body>','<body>'+link,1),'utf8')
    temp=path.with_suffix('.performing.tmp')
    temp.write_text(json.dumps(project,ensure_ascii=False,separators=(',',':')),'utf-8')
    os.replace(temp,path)
    return True


def write_performance_page(folder,project,form):
    from tempo_display import reference_tempo_caption
    sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'HTML'))
    try:
        from printing.performance import html_document,LAYOUT_SCRIPT
    finally:
        sys.path.pop(0)
    html,*_=html_document(project,form,measure_timeline(project),None,reference_tempo_caption(project['accepted_vocal_project']))
    preview_ui='<nav style="padding:8px">按整首反复顺序试听　<audio controls src="preview.wav"></audio>'
    if (folder/'singing_preview.wav').is_file():
        preview_ui+='　原唱和吉他　<audio controls src="singing_preview.wav"></audio>'
    preview_ui+='　<a href="弹唱反复.mid">导出可编辑音符</a></nav><style>@media print{nav{display:none}}</style>'
    html=html.replace('<body>','<body>'+preview_ui).replace('</body>','<script>document.fonts.ready.then('+LAYOUT_SCRIPT+');</script></body>')
    from tempfile import NamedTemporaryFile
    with NamedTemporaryFile(mode='w',encoding='utf8',dir=folder,delete=False,suffix='.tmp') as temp:
        temp.write(html)
    os.replace(temp.name,folder/'弹唱谱.html')

