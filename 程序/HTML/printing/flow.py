"""Continue an overwide measure without cutting a note or shrinking its clock.

Atomic symbols (words, noteheads, fingering diagrams and rhythm stems) belong
to exactly one time segment and are never clipped. Continuous staff, beam and
slur strokes are clipped at the real time boundary, with an explicit continued
measure label. Cuts through sounding notes are deliberately unsupported.
"""
from copy import deepcopy
from bisect import bisect_left
import math,re
from xml.etree import ElementTree as ET
from platform_runtime import CHROME
from .notation import NS,node

DRAWABLE={'text','circle','ellipse','line','rect','path','polyline','polygon'}


def tag(e):return e.tag.rsplit('}',1)[-1]


def safe_cuts(unit,context):
    project=context['project'];timeline=context['timeline'];duration=unit['time_duration']
    guitar=project['arrangements']['guitar']['notes'];vocal=project['accepted_vocal_project'];events=vocal['events']
    # The event list may split one sustained note into tied printed pieces.
    # Inspect the underlying note as well as the printed piece boundaries.
    vocal_notes=vocal.get('quantized_notes')
    def sounding(note,at):
        begin=min(note['start_tick'],note.get('playback_start_tick',note['start_tick']))
        end=max(note['end_tick'],note.get('playback_end_tick',note['end_tick']))
        return begin<at<end
    guitar_measures={unit['number'],*[v['source_measure'] for v in unit.get('variants',[])]}
    vocal_measures={int(v.get('data-source-measure',unit['number'])) for v in unit['voices']}
    result=[];rejected=[]
    for cut in range(480,int(duration),480):
        crossing=[]
        for number in guitar_measures:
            absolute=timeline[number-1]['start_tick']+cut
            crossing += [('guitar',n['id']) for n in guitar if sounding(n,absolute)]
        for number in vocal_measures:
            absolute=timeline[number-1]['start_tick']+cut
            crossing += [('vocal',e['id']) for e in events if e.get('pitch_midi') is not None and not e.get('grace') and e['start_tick']<absolute<e['start_tick']+e['duration_ticks']]
            if vocal_notes is not None:
                crossing += [('vocal_source_note',n['id']) for n in vocal_notes if not n.get('grace') and sounding(n,absolute)]
        if crossing:rejected.append({'tick':cut,'reason':'sounding_note_crosses_cut','notes':crossing})
        else:result.append(cut)
    return result,rejected


def owner(tick,start,end,duration):
    return start-.001<=tick<end-.001 or abs(end-duration)<.001 and abs(tick-duration)<.001


def range_geometry(atoms,charts,unit,start,end,origin,scale):
    duration=unit['time_duration'];selected=[a for a in atoms if owner(a['tick'],start,end,duration)]
    relevant=[a for a in selected if not a['prefix']]
    left=unit['row_left_gutter'] if start==0 else 18.
    right=unit['row_right_gutter'] if end==duration else 18.
    for a in relevant:
        left=max(left,origin+start*scale-a['box']['left']+6)
        right=max(right,a['box']['right']-(origin+end*scale)+6)
    return {'start':start,'end':end,'left':left,'right':right,
            'width':36+left+(end-start)*scale+right,'atoms':[a['id'] for a in selected]}


def partition(atoms,unit,cuts,origin,page_width,lyric_size):
    scale=unit['time_scale'];duration=unit['time_duration'];points=[0,*cuts,duration]
    minimum=max(8.7/(lyric_size*.75), unit.get('minimum_chart_scale', 0));budget=page_width/minimum
    dp={0:(0,0.,[])}
    for end_index in range(1,len(points)):
        end=points[end_index];best=None
        for start in points[:end_index]:
            if start not in dp:continue
            geometry=range_geometry(atoms,None,unit,start,end,origin,scale)
            if geometry['width']>budget+.001:continue
            previous=dp[start];candidate=(previous[0]+1,previous[1]+geometry['width']**2,previous[2]+[geometry])
            if best is None or candidate[:2]<best[:2]:best=candidate
        if best:dp[end]=best
    if duration not in dp or len(dp[duration][2])<2:return None
    ranges=dp[duration][2];font_scale=min(.5,page_width/max(r['width'] for r in ranges))
    return ranges,font_scale


def measure(root,unit):
    """Measure the actual browser font and every drawable in native SVG units."""
    from playwright.sync_api import sync_playwright
    parents={e:p for p in root.iter() for e in p};atoms=[];leaves=[];serial=0
    def in_defs(e):
        while e in parents:
            e=parents[e]
            if tag(e)=='defs':return True
        return False
    def under_atom(e):
        while e in parents:
            e=parents[e]
            if e.get('data-flow-atom'):return True
        return False
    for e in root.iter():
        if in_defs(e) or under_atom(e):continue
        kind=tag(e)
        atomic=(e.get('data-inline-chart')=='true' or e.get('data-action-kind') is not None or
                e.get('data-note-id') is not None or e.get('class')=='vocal-time-glyph' or
                e.get('data-rhythm-tick') is not None or kind in ('text','circle','ellipse'))
        if atomic:
            serial+=1;e.set('data-flow-atom',str(serial));atoms.append(e)
        elif kind in DRAWABLE:
            serial+=1;e.set('data-flow-leaf',str(serial));leaves.append(e)
    source=ET.tostring(root,encoding='unicode')
    with sync_playwright() as pw:
        browser=pw.chromium.launch(executable_path=CHROME,headless=True)
        page=browser.new_page(viewport={'width':2000,'height':2000})
        page.set_content('<!doctype html><style>body{margin:0;font-family:"Microsoft YaHei",sans-serif}svg{max-width:none}</style>'+source)
        page.evaluate('document.fonts.ready')
        metrics=page.evaluate('''()=>{
          const root=document.querySelector('svg'),inv=root.getScreenCTM().inverse();
          const point=(x,y,m)=>new DOMPoint(x,y).matrixTransform(m);
          const matrix=e=>{const m=inv.multiply(e.getScreenCTM());return [m.a,m.b,m.c,m.d,m.e,m.f]};
          const inverseParent=e=>{const m=inv.multiply(e.parentElement.getScreenCTM()).inverse();return [m.a,m.b,m.c,m.d,m.e,m.f]};
          const box=e=>{const r=e.getBoundingClientRect(),a=point(r.left,r.top,inv),b=point(r.right,r.bottom,inv);return {left:a.x,right:b.x,top:a.y,bottom:b.y}};
          const origin=matrix(root.querySelector('[data-print-measure]'))[4];
          return {origin,atoms:[...root.querySelectorAll('[data-flow-atom]')].map(e=>{
            const text=e.tagName==='text'?e:e.querySelector('text');let p;
            if(e.dataset.inlineChart)p=point(0,0,e.getScreenCTM());
            else if(text)p=point(+text.getAttribute('x'),+text.getAttribute('y'),text.getScreenCTM());
            else if(e.tagName==='circle'||e.tagName==='ellipse')p=point(+e.getAttribute('cx'),+e.getAttribute('cy'),e.getScreenCTM());
            else {const shaft=e.matches('line')?e:e.querySelector('line');p=shaft?point(+shaft.getAttribute('x1'),+shaft.getAttribute('y1'),shaft.getScreenCTM()):point(e.getBoundingClientRect().left,0,new DOMMatrix());}
            return {id:e.dataset.flowAtom,box:box(e),anchor_x:point(p.x,p.y,inv).x,matrix:matrix(e)};
          }),leaves:[...root.querySelectorAll('[data-flow-leaf]')].map(e=>({id:e.dataset.flowLeaf,box:box(e),inverse_parent:inverseParent(e)}))};
        }''')
        browser.close()
    by_id={a['id']:a for a in metrics['atoms']};ticks=sorted(set(unit['clock_points'].values()))
    for e in atoms:
        a=by_id[e.get('data-flow-atom')];a['prefix']=parents[e] is root and tag(e)=='text' and (e.text or '') in ('T','A','B')
        a['kind']='chart' if e.get('data-inline-chart') else 'glyph'
        if e.get('class')=='vocal-time-glyph':tick=float(e.get('data-start-tick'))
        else:
            inferred=(a['anchor_x']-metrics['origin'])/unit['time_scale']
            tick=min([0,unit['time_duration'],*ticks],key=lambda t:abs(t-inferred))
        if a['prefix'] or e.get('data-measure-label'):tick=0.
        a['tick']=float(tick)
        if a['kind']=='chart':
            raw=e.get('data-start-tick');instance=next((c for c in unit['charts'] if c['node'].get('data-start-tick')==raw and c['key']==e.get('data-chart-key')),None)
            a['end_tick']=float(instance['node'].get('data-end-tick',unit['time_end']))-unit['time_start'] if instance else -1
    return metrics


def rename_ids(root,prefix):
    replacements={e.get('id'):prefix+e.get('id') for e in root.iter() if e.get('id')}
    for e in root.iter():
        for k,v in list(e.attrib.items()):
            if k=='id':e.set(k,replacements[v])
            elif v.startswith('#') and v[1:] in replacements:e.set(k,'#'+replacements[v[1:]])
            elif 'url(#' in v:
                for old,new in replacements.items():v=v.replace('url(#'+old+')','url(#'+new+')')
                e.set(k,v)


def fragment_root(canonical,unit,metrics,geometry,index,total,native_width):
    atoms={a['id']:a for a in metrics['atoms']};leaves={a['id']:a for a in metrics['leaves']}
    start,end=geometry['start'],geometry['end'];origin=metrics['origin'];q=unit['time_scale']
    h=float(canonical.get('height'));delta=36+geometry['left']-(origin+start*q)
    clip_left=0. if start==0 else origin+start*q
    clip_right=float(canonical.get('width')) if end==unit['time_duration'] else origin+end*q
    result=node('svg',viewBox=f'0 0 {native_width:g} {h+32:g}',width=native_width,height=h+32,overflow='hidden',
                data_time_axis='guitar-uniform',data_pixels_per_tick=q,data_fragment='true',data_fragment_measure=unit['number'],
                data_fragment_start_tick=start,data_fragment_end_tick=end,data_fragment_index=index+1,data_fragment_count=total)
    defs=node('defs');result.append(defs);body=node('g',transform=f'translate({delta:g},0)');result.append(body)
    clone=deepcopy(canonical);rename_ids(clone,f'flow_m{unit["number"]}_p{index+1}_')
    parents={e:p for p in clone.iter() for e in p}
    for e in list(clone.iter()):
        aid=e.get('data-flow-atom')
        if aid and aid not in geometry['atoms']:
            parents[e].remove(e)
    parents={e:p for p in clone.iter() for e in p}
    clipped=removed=0
    for e in list(clone.iter()):
        lid=e.get('data-flow-leaf')
        if lid is None:continue
        rec=leaves[lid];b=rec['box'];parent=parents[e]
        if e.get('class')=='tab-string-line':
            a0,b0,c0,d0,tx,ty=rec['inverse_parent']
            if abs(b0)+abs(c0)>1e-6:
                raise ValueError('续行六线谱的坐标轴发生旋转。')
            printed_scale=unit['fragment_print_scale']
            e.set('x1',str(a0*(12/printed_scale-delta)+tx))
            e.set('x2',str(a0*(native_width-2/printed_scale-delta)+tx))
            continue
        if end<unit['time_duration'] and abs(b['right']-b['left'])<.001 and abs(b['left']-clip_right)<.001:
            parent.remove(e);removed+=1;continue
        if b['right']<clip_left-.001 or b['left']>clip_right+.001:
            parent.remove(e);removed+=1;continue
        if b['left']>=clip_left-.001 and b['right']<=clip_right+.001:continue
        # Put a clipping wrapper in the original parent's coordinate system.
        # Transform the canonical time window through that parent's inverse.
        a,b0,c,d,tx,ty=rec['inverse_parent']
        points=[(a*x+c*y+tx,b0*x+d*y+ty) for x,y in [(clip_left,0),(clip_right,0),(clip_right,h),(clip_left,h)]]
        key=f'flow_clip_m{unit["number"]}_p{index+1}_{lid}'
        cp=node('clipPath',id=key,clipPathUnits='userSpaceOnUse');cp.append(node('polygon',points=' '.join(f'{x:.8f},{y:.8f}' for x,y in points)));defs.append(cp)
        wrapper=node('g',clip_path=f'url(#{key})',data_flow_clipped='true',data_flow_clip_left=clip_left+delta,data_flow_clip_right=clip_right+delta)
        at=list(parent).index(e);parent.remove(e);wrapper.append(e);parent.insert(at,wrapper);clipped+=1
    # Empty navigation metadata belongs to the original start/end, once.
    end_markers={'repeat_end','ds','fine','to_coda'}
    parents={e:p for p in clone.iter() for e in p}
    for e in list(clone.iter()):
        if e.get('data-print-marker'):
            tick=unit['time_duration'] if e.get('data-print-marker') in end_markers else 0.
            if not owner(tick,start,end,unit['time_duration']):parents[e].remove(e)
    for child in list(clone):body.append(child)
    if start:
        # A fresh system prefix supplies context, not another musical barline.
        for e in canonical:
            if tag(e)=='line' and e.get('x1')=='0' and e.get('y1')==e.get('y2'):
                line=deepcopy(e);line.set('x2',str(36+geometry['left']));result.append(line)
            elif tag(e)=='line' and e.get('x1')==e.get('x2')=='0':result.append(deepcopy(e))
            elif tag(e)=='text' and (e.text or '') in ('T','A','B'):
                copy=deepcopy(e);copy.attrib.pop('data-flow-atom',None);copy.set('data-display-context','tab-prefix');result.append(copy)
        result.append(node('text',str(unit['display_number'])+'（续）',x=36+geometry['left']+3,y=18,font_size=16,fill='#333',data_continued_measure=unit['number']))
        for kind,first,last in sorted({(m['kind'],m['first'],m['last']) for m in unit.get('volta_spans',[])}):
            if first<=unit['number']<=last:result.append(node('text',kind.rsplit('_',1)[-1]+'.（续）',x=36+geometry['left']+6,y=49,font_size=18,fill='#111',data_display_repeat_context=kind))
    beat_start=start/480+1;beat_end=end/480
    beats=f'第{beat_start:g}拍' if beat_start==beat_end else f'第{beat_start:g}—{beat_end:g}拍'
    caption=f'第{unit["display_number"]}小节' if unit.get('expressive_ending') else f'第{unit["display_number"]}小节，{beats}'
    if index:caption='← '+caption+'（续）'
    if index<total-1:caption+='，本小节接下行 →'
    if geometry.get('rest_continuations'):caption+='；人声休止接上行'
    result.append(node('text',caption,x=36,y=h+22,font_size=18,fill='#333',data_fragment_caption='true'))
    note_count=sum(1 for e in result.iter() if e.get('data-note-id'))
    evidence={'source_measure':unit['number'],'printed_measure':unit['display_number'],'index':index+1,'parts':total,
              'start_tick':start,'end_tick':end,'pixels_per_tick':q,'font_scale_scope':'same_for_all_parts',
              'atomic_symbols':geometry['atoms'],'linear_strokes_clipped':clipped,'outside_strokes_omitted':removed,
              'source_noteheads':note_count,'context_chord_repeated':False,
              'rest_continuations':geometry.get('rest_continuations',[]),
              'sounding_note_cut':False,'rest_time_and_source_music_unchanged':True}
    return result,h+32,[{'fragment':evidence}]


def split_bar(unit,charts,page_width,make_row,lyric_size,context):
    cuts,rejected=safe_cuts(unit,context)
    if not cuts:return None,{'reason':'no_cut_avoids_sounding_notes','rejected_cuts':rejected}
    full_width=36+unit['row_left_gutter']+unit['width']+unit['row_right_gutter']
    canonical,h,details=make_row([unit],charts,full_width)
    metrics=measure(canonical,unit)
    planned=partition(metrics['atoms'],unit,cuts,metrics['origin'],page_width,lyric_size)
    if planned is None:return None,{'reason':'atomic_symbols_or_safe_intervals_still_too_wide','safe_cuts':cuts,'rejected_cuts':rejected}
    ranges,font_scale=planned
    assert ranges[0]['start']==0 and ranges[-1]['end']==unit['time_duration']
    assert all(a['end']==b['start'] for a,b in zip(ranges,ranges[1:]))
    assert all(r['end'] in cuts for r in ranges[:-1])
    for geometry in ranges:
        continued=[]
        if geometry['start']:
            for layer in unit['voices']:
                number=int(layer.get('data-source-measure',unit['number']));absolute=context['timeline'][number-1]['start_tick']+geometry['start']
                for event in context['project']['accepted_vocal_project']['events']:
                    if event.get('pitch_midi') is None and event['start_tick']<absolute<event['start_tick']+event['duration_ticks']:
                        continued.append({'source_measure':number,'event_id':event['id']})
        geometry['rest_continuations']=continued
    assigned=[aid for r in ranges for aid in r['atoms']]
    assert sorted(assigned)==sorted(a['id'] for a in metrics['atoms']), 'Visible atoms must occur exactly once.'
    bars = context['project']['accepted_vocal_project']['timing'].get('measure_timeline', [])
    if unit['number'] <= len(bars):
        unit['expressive_ending'] = bars[unit['number']-1].get('listening_expression')
    rows=[]
    native_width=page_width/font_scale
    unit['fragment_print_scale']=font_scale
    for i,g in enumerate(ranges):
        # Give a short continuation its fair share of the sheet. Re-lay out time positions,
        # retaining chart, text and notehead sizes. Re-measure the actual SVG atoms after spacing.
        part_unit,part_svg,part_metrics,geometry=unit,canonical,metrics,g
        if native_width-g['width']>1:
            from .proportional import synchronize
            part_unit=deepcopy(unit)
            q=unit['time_scale']+(native_width-g['width'])/(g['end']-g['start'])
            full=36+unit['row_left_gutter']+q*unit['time_duration']+unit['row_right_gutter']
            synchronize([part_unit],full)
            part_svg,_,_=make_row([part_unit],charts,full)
            part_metrics=measure(part_svg,part_unit)
            geometry=range_geometry(part_metrics['atoms'],None,part_unit,g['start'],g['end'],part_metrics['origin'],part_unit['time_scale'])
            geometry['rest_continuations']=g.get('rest_continuations',[])
            if geometry['width']>native_width+1 or set(geometry['atoms'])!=set(g['atoms']):
                part_unit,part_svg,part_metrics,geometry=unit,canonical,metrics,g
        rows.append(fragment_root(part_svg,part_unit,part_metrics,geometry,i,len(ranges),native_width))

    # Verify actual visible metadata against the intact source drawing. These
    # are the rendered nodes, not a hidden semantic copy in definitions.
    from .engine import collect_semantics,rhythm,actions
    from collections import Counter
    for read in (collect_semantics,rhythm,actions):
        expected=read(canonical)
        if isinstance(expected,tuple):
            actual=[Counter() for _ in expected]
            for root,_,_ in rows:
                for a,b in zip(actual,read(root)):a.update(b)
            assert tuple(actual)==expected
        else:
            actual=Counter()
            for root,_,_ in rows:actual.update(read(root))
            assert actual==expected
    audit={'source_measure':unit['number'],'safe_cuts':cuts,'rejected_cuts':rejected,'font_scale':font_scale,
           'ranges':ranges,'source_drawable_atoms':len(metrics['atoms']),'source_drawable_strokes':len(metrics['leaves']),
           'atomic_symbols_preserved_exactly_once':True,'visible_semantics_preserved':True,
           'linear_clip_windows_cover_source_drawing':True,'note_pitch_duration_and_action_changed':False}
    return (rows,font_scale),audit
