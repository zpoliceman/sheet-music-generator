"""将现有默认吉他谱另存为参考弹唱谱结构的PDF及逐页JPG。"""
from __future__ import annotations
import argparse
from collections import Counter
from datetime import datetime,timezone,timedelta
import hashlib
import html
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile
from xml.etree import ElementTree as ET

HTML=Path(__file__).resolve().parents[1]
ROOT=HTML.parent
sys.path.insert(0,str(ROOT/'tools'))
from platform_runtime import CHROME, PRINT_PYTHON
from workspace_location import is_score_source
from tempo_display import opening_meter, reference_tempo_caption
from .vertical_profile import FIRST_VOICE_MM, SYSTEM_GAP_MM, PX_PER_MM, paginate, PLACE_LABELS, SIDE_MM, TOP_MM, BOTTOM_MM
PAGE_W=(210-2*SIDE_MM)*PX_PER_MM
PAGE_H=(297-TOP_MM-BOTTOM_MM)*PX_PER_MM


def safe_title(title):
    value=re.sub(r'[^\w\u4e00-\u9fff .（）()\-]+','_',title).strip(' .')[:96]
    return value or '曲谱'


def meter_caption(voice):
    return '/'.join(str(value) for value in opening_meter(voice))


def proportional_paper_width(units,requested=None):
    native=max(u['width'] for u in units)+36+units[0]['row_left_gutter']+units[0]['row_right_gutter']
    needed=native*(8.7/(26*.75))*25.4/96+2*SIDE_MM
    if requested is not None:return requested,needed
    import math
    return 210.,needed


def actions(root):
    return Counter(tuple(sorted((k,v) for k,v in e.attrib.items() if k.startswith('data-action-') or k=='data-note-ids')) for e in root.iter() if e.get('data-action-kind'))


def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()
def save(path,data):path.write_text(json.dumps(data,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')


def navigation_and_variant_check(page):
    return page.locator('.music-row').evaluate_all('''(rows, firstVoicePx) => {
        const issues=[], variantRows=[];
        let markerChartPairs=0;
        const shapes='text,line,path,circle,ellipse,rect,polygon,polyline';
        function ink(e){
            const r=e.getBoundingClientRect(), m=e.getScreenCTM(), style=getComputedStyle(e);
            const half=style.stroke==='none'?0:parseFloat(style.strokeWidth)/2;
            return {left:r.left-half*Math.hypot(m.a,m.c),right:r.right+half*Math.hypot(m.a,m.c),
                    top:r.top-half*Math.hypot(m.b,m.d),bottom:r.bottom+half*Math.hypot(m.b,m.d)};
        }
        for(const row of rows){
            const charts=[...row.querySelectorAll('[data-inline-chart]')].map(e=>[e,e.getBoundingClientRect()]);
            for(const group of row.querySelectorAll('[data-volta-kind],[data-print-marker]')){
                for(const e of group.querySelectorAll(shapes)){
                    const a=ink(e);
                    for(const [chart,b] of charts){
                        markerChartPairs++;
                        if(a.left<b.right && b.left<a.right && a.top<b.bottom && b.top<a.bottom)
                            issues.push({kind:'navigation_chart_overlap',marker:group.dataset.voltaKind||group.dataset.printMarker,
                                         measure:chart.closest('[data-print-measure]').dataset.printMeasure,chord:chart.dataset.chordName});
                    }
                }
            }
            const variants=[...row.querySelectorAll('[data-variant-source-measure],[data-variant-caption]')];
            if(!variants.length)continue;
            const main=[...row.querySelectorAll('[data-shared-tab]')].filter(e=>!e.closest('[data-variant-source-measure]'));
            const strings=main.flatMap(e=>[...e.querySelectorAll('.tab-string-line')].map(ink));
            const staffBottom=Math.max(...strings.map(r=>r.bottom));
            const inkBottom=Math.max(...main.map(e=>e.getBoundingClientRect().bottom));
            const voices=[...row.querySelectorAll('svg[data-vocal-pass]')];
            const voiceInk=v=>[...v.querySelectorAll(shapes)].filter(e=>e.getAttribute('fill')!=='white').map(ink);
            const firstTop=Math.min(...voices.filter(v=>v.dataset.vocalPass==='1').flatMap(voiceInk).map(r=>r.top));
            // The first baseline sits 7 mm below string 6. A projecting stem can require extra clearance.
            const limit=Math.max(staffBottom+firstVoicePx,inkBottom+.8*96/25.4)+1;
            const measure=row.querySelector('[data-variant-source-measure]').dataset.variantCanonicalMeasure;
            const detail={measure,gap_mm:(firstTop-staffBottom)*25.4/96,limit_mm:(limit-staffBottom)*25.4/96};
            variantRows.push(detail);
            if(!Number.isFinite(detail.gap_mm)||firstTop>limit)issues.push({kind:'variant_main_tab_vocal_gap',...detail});
            const voiceBottom=Math.max(...voices.flatMap(voiceInk).map(r=>r.bottom));
            for(const variant of variants){
                const b=variant.getBoundingClientRect();
                if(b.top<voiceBottom || b.bottom>row.getBoundingClientRect().bottom+.5)
                    issues.push({kind:'variant_vertical_bounds',measure,voiceBottom,top:b.top,bottom:b.bottom});
            }
        }
        return {issues,variantRows,markerChartPairs};
    }''', FIRST_VOICE_MM*PX_PER_MM)


def browser_render(input_html,pdf):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser=p.chromium.launch(executable_path=CHROME,headless=True)
        page=browser.new_page(viewport={'width':1000,'height':1400})
        errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
        page.goto(input_html.resolve().as_uri(),wait_until='load');page.evaluate('document.fonts.ready');page.emulate_media(media='print')
        page.evaluate(PLACE_LABELS)
        input_html.write_text(page.content(),encoding='utf8')
        bounds=page.evaluate('''() => [...document.querySelectorAll('.sheet')].map((sheet,index)=>{
            const footer=sheet.querySelector('footer').getBoundingClientRect(),rows=[...sheet.querySelectorAll('.music-row')];
            return {page:index+1,rows:rows.length,last_music_bottom:rows.at(-1).getBoundingClientRect().bottom,footer_top:footer.top,
                horizontal_overflow:sheet.scrollWidth-sheet.clientWidth,charts:sheet.querySelectorAll('[data-inline-chart]').length};
        })''')
        save(pdf.parent/'evidence/browser_layout.json',{'passed':not errors and all(b['last_music_bottom']<=b['footer_top']+.5 and b['horizontal_overflow']<=1 for b in bounds),'page_errors':errors,'pages':bounds})
        assert not errors,errors
        assert all(b['last_music_bottom']<=b['footer_top']+.5 and b['horizontal_overflow']<=1 and 1<=b['rows'] for b in bounds),bounds
        collisions=page.evaluate('''() => {
            const problems=[];let count=0;
            function box(e){let b=e.getBoundingClientRect();return {text:e.textContent,x:b.x,y:b.y,width:b.width,height:b.height};}
            function record(kind,unit,a,b){problems.push({kind,measure:unit.dataset.printMeasure,a,b});}
            function pairs(kind,unit,list){const boxes=list.map(box).sort((a,b)=>a.x-b.x);
                for(let i=1;i<boxes.length;i++){const a=boxes[i-1],b=boxes[i];
                    if(Math.min(a.y+a.height,b.y+b.height)-Math.max(a.y,b.y)>1 && a.x+a.width>b.x+.35)record(kind,unit,a,b);
                }
            }
            for(const unit of document.querySelectorAll('[data-print-measure]')){
                const matrix=unit.getScreenCTM(),left=new DOMPoint(0,0).matrixTransform(matrix).x;
                const right=new DOMPoint(+unit.dataset.barWidth,0).matrixTransform(matrix).x;
                const rowBox=unit.closest('.music-row').getBoundingClientRect();
                const diagrams=[...unit.querySelectorAll(':scope > [data-inline-chart]')];count+=diagrams.length;
                for(const e of diagrams){const b=box(e);if(b.x<rowBox.left-.8 || b.x+b.width>rowBox.right+.8)record('diagram_outside_row',unit,b,{left:rowBox.left,right:rowBox.right});}
                pairs('diagram_overlap',unit,diagrams);
                for(const alt of unit.querySelectorAll('[data-variant-source-measure]')){
                    const charts=[...alt.querySelectorAll('[data-inline-chart]')];count+=charts.length;pairs('variant_diagram_overlap',unit,charts);
                    for(const chart of charts){const b=box(chart);if(b.x<rowBox.left-.8 || b.x+b.width>rowBox.right+.8)record('variant_diagram_outside_row',unit,b,{left:rowBox.left,right:rowBox.right});}
                    const staff=alt.querySelector('[data-shared-tab]');
                    if(charts.length && Math.max(...charts.map(e=>e.getBoundingClientRect().bottom))>staff.getBoundingClientRect().top-1)record('variant_diagram_tab_overlap',unit,charts.map(box),box(staff));
                }
                for(const tab of unit.querySelectorAll('[data-shared-tab]'))for(let string=1;string<=6;string++)pairs('tab_same_string_overlap',unit,[...tab.querySelectorAll('g[data-note-id][data-string="'+string+'"] > text')]);
                for(const layer of unit.querySelectorAll('svg[data-vocal-pass]')){
                    pairs('numeral_overlap',unit,[...layer.querySelectorAll('g.vocal-time-glyph > text')]);
                    pairs('lyric_overlap',unit,[...layer.querySelectorAll('text')].filter(t=>+t.getAttribute('y')>=160 && +t.getAttribute('y')<=185 && t.textContent.trim()));
                }
                const tab=unit.querySelector('[data-shared-tab]'),voices=[...unit.querySelectorAll('svg[data-vocal-pass]')];
                const ink = group => [...group.querySelectorAll('text,path,line,circle,ellipse,polygon,polyline,rect')]
                    .filter(e=>e.getAttribute('fill')!=='white').map(e=>{
                        const r=e.getBoundingClientRect(), pad=(+e.getAttribute('stroke-width')||0)*e.getScreenCTM().a/2;
                        return {x:r.left-pad,y:r.top-pad,right:r.right+pad,bottom:r.bottom+pad};
                    });
                for(const [k,voice] of voices.entries()){
                    const previous=k?voices[k-1]:tab;
                    if(!previous)continue;
                    const upper=ink(previous),lower=ink(voice);
                    for(const a of upper)for(const b of lower)
                        if(a.right>b.x+.1 && b.right>a.x+.1 && a.bottom>b.y+.1 && b.bottom>a.y+.1)
                            record(k?'vocal_pass_overlap':'tab_vocal_overlap',unit,a,b);
                }
                if(diagrams.length && Math.max(...diagrams.map(e=>e.getBoundingClientRect().bottom))>tab.getBoundingClientRect().top-1)record('diagram_tab_overlap',unit,diagrams.map(box),box(tab));
            }
            for(const row of document.querySelectorAll('.music-row')){
                // Check the finished glyphs, including adjacent measures and extra passes.
                const noteBoxes = [...row.querySelectorAll('[data-note-id] text, .vocal-time-glyph text')].map(box);
                for (const line of row.querySelectorAll('[data-barline]')) {
                    const b = box(line), m = line.getScreenCTM();
                    const half = parseFloat(line.getAttribute('stroke-width')) * Math.hypot(m.a,m.b) / 2;
                    for (const n of noteBoxes) {
                        if (Math.min(b.y+b.height,n.y+n.height)-Math.max(b.y,n.y) > 1 &&
                            b.x+half > n.x+.15 && n.x+n.width > b.x-half+.15)
                            record('barline_touches_note',line.closest('[data-print-measure]'),b,n);
                    }
                }
                const charts=[...row.querySelectorAll('[data-inline-chart],[data-continuation-chart]')];
                for(let i=0;i<charts.length;i++)for(let j=i+1;j<charts.length;j++){
                    const a=box(charts[i]),b=box(charts[j]);
                    if(Math.min(a.y+a.height,b.y+b.height)-Math.max(a.y,b.y)>1 && Math.min(a.x+a.width,b.x+b.width)-Math.max(a.x,b.x)>.35)
                        record('row_diagram_overlap',charts[i].closest('[data-print-measure]'),a,b);
                }
                for(const chart of row.querySelectorAll('[data-continuation-chart]')){
                    const a=box(chart),r=row.getBoundingClientRect();
                    if(a.x<r.left-.8||a.x+a.width>r.right+.8)record('continued_chord_outside_row',row.querySelector('[data-print-measure]'),a,{left:r.left,right:r.right});
                    const staff=row.querySelector('[data-shared-tab]');
                    if(staff&&chart.getBoundingClientRect().bottom>staff.getBoundingClientRect().top-1)record('continued_chord_tab_overlap',row.querySelector('[data-print-measure]'),a,box(staff));
                }
                for(const chart of row.querySelectorAll('[data-inline-chart]')){
                    const m=chart.getScreenCTM();
                    const aspect=Math.hypot(m.a,m.b)/Math.hypot(m.c,m.d);
                    if(Math.abs(aspect-1)>.002)
                        record('distorted_chord_chart',chart.closest('[data-print-measure]'),{aspect},{expected:1});
                }
                const passes=[...new Set([...row.querySelectorAll('svg[data-vocal-pass]')].map(v=>v.dataset.vocalPass))];
                for(const pass of passes){
                    const layers=[...row.querySelectorAll('svg[data-vocal-pass]')].filter(v=>v.dataset.vocalPass===pass);
                    pairs('row_vocal_overlap',row.querySelector('[data-print-measure]'),layers.flatMap(v=>[...v.querySelectorAll('g.vocal-time-glyph > text')]));
                    pairs('row_lyric_overlap',row.querySelector('[data-print-measure]'),layers.flatMap(v=>[...v.querySelectorAll('text')].filter(t=>+t.getAttribute('y')>=160 && +t.getAttribute('y')<=185 && t.textContent.trim())));
                }
            }
            return {passed:!problems.length,inline_diagrams_checked:count,diagram_boundary_scope:'actual_row_canvas',cross_measure_diagram_overlap_checked:true,issues:problems};
        }''')
        geometry=navigation_and_variant_check(page)
        collisions['variant_rows_checked']=geometry['variantRows']
        collisions['navigation_chart_pairs_checked']=geometry['markerChartPairs']
        collisions['issues'].extend(geometry['issues'])
        from guitar_technique_notation import technique_collisions
        collisions['issues'].extend(technique_collisions(page))
        collisions['passed']=not collisions['issues']
        save(pdf.parent/'evidence/text_collision_check.json',collisions)
        assert collisions['passed'],collisions['issues'][:12]
        from score_follow_capture import capture
        capture(page, pdf.parent, 'guitar')
        page.pdf(path=str(pdf),prefer_css_page_size=True,print_background=True,display_header_footer=False,tagged=True)
        browser.close()


def collect_semantics(root):
    notes=Counter();vocal=Counter()
    for e in root.iter():
        if e.get('data-note-id'):notes[tuple(e.get(k) for k in ('data-note-id','data-string','data-fret','data-start-tick','data-continuation'))]+=1
        if e.get('data-event-id'):vocal[tuple(e.get(k) for k in ('data-event-id','data-part','data-start-tick','data-grace'))]+=1
    return notes,vocal


def rhythm(root):
    return Counter(tuple(e.get(k) for k in ('data-rhythm-tick','data-rhythm-duration','data-flags')) for e in root.iter() if e.get('data-rhythm-tick') is not None)


def verify_charts(units,rendered_roots):
    from .layout import NS
    originals=[c for u in units for cs in [u['charts'],*[a['charts'] for a in u.get('variants',[])]] for c in cs]
    rendered=[c for root in rendered_roots for c in root.iter(NS+'g') if c.get('data-inline-chart')=='true']
    assert len(originals)==len(rendered)
    for source,output in zip(originals,rendered):
        assert output.get('data-chart-key')==source['key']
        assert output.get('data-start-tick')==source['node'].get('data-start-tick')
        if output.find('.//'+NS+'g[@class="grip"]') is not None:
            def fingering(root):
                strings=sorted(float(e.get('x1')) for e in root.iter() if e.get('class')=='string-line')
                frets=sorted(float(e.get('y1')) for e in root.iter() if e.get('class')=='fret-line')
                assert len(strings)==6 and len(frets)>=5
                pos=next((int(re.search(r'\d+',e.text)[0]) for e in root.iter()
                          if e.get('class') in ('position-label','position')),1)
                string=lambda x:6-min(range(6),key=lambda i:abs(strings[i]-float(x)))
                fret=lambda y:pos+int((float(y)-frets[0])/(frets[1]-frets[0]))
                marks=[]
                for e in root.iter():
                    cls=e.get('class')
                    if cls=='pressed-string':marks.append((string(e.get('cx')),fret(e.get('cy'))))
                    elif cls=='string-status':marks.append((string(e.get('x')),0 if e.text=='○' else -1))
                    elif cls=='barre':marks.append((string(e.get('x1')),string(e.get('x2')),fret(e.get('y1'))))
                return sorted(marks)
            assert fingering(source['node'])==fingering(output),source['key']
            continue
        center=float(source['node'].find(NS+'text').get('x'))
        expected=[]
        for e in source['node'].iter():
            if e.get('class') in ('string-line','fret-line','pressed-string','string-status','barre'):
                expected.append(e)
        actual=[e for e in output.iter() if e.get('class') in ('string-line','fret-line','pressed-string','string-status','barre')]
        assert len(expected)==len(actual)
        for a,b in zip(expected,actual):
            assert a.tag==b.tag and a.get('class')==b.get('class') and a.text==b.text
            for attr in ('x','x1','x2','cx'):
                if a.get(attr) is not None:assert abs(float(b.get(attr))-(float(a.get(attr))-center))<.002
            for attr in ('y','y1','y2','cy'):
                if a.get(attr) is not None:assert abs(float(b.get(attr))-(float(a.get(attr))-70)*.9)<.002
    return len(rendered)


def verify_tab_marks(roots, units, plan, guide):
    from .chord_guides import NS, shared_visits, tab_attacks, tab_mark

    timeline = plan['actual_measure_timeline']
    visits = {u['number']: shared_visits(u) for u in units}
    checked = 0
    for root in roots:
        for unit in root.iter(NS+'g'):
            if unit.get('data-print-measure') is None:
                continue
            number = int(unit.attrib['data-print-measure'])
            lanes = [(unit, number, visits[number])]
            for branch in unit.findall(NS+'g[@data-variant-source-measure]'):
                source = int(branch.attrib['data-variant-source-measure'])
                lanes.append((branch, source, [source]))
            for lane, measure, occurrences in lanes:
                for tab in lane.findall(NS+'g[@data-shared-tab="true"]'):
                    for note in tab_attacks(tab):
                        expected = tab_mark(note, measure, occurrences, timeline, guide, '×')
                        glyph = note.find(NS+'text')
                        actual = glyph.text if glyph is not None else None
                        if actual != expected:
                            raise ValueError(f"第{measure}小节音符 {note.attrib['data-note-id']} "
                                             f"六线谱字形应为 {expected!r}，实印 {actual!r}")
                        checked += 1
    return checked


def verify_variant_branches(roots, plan):
    from guitar_repeat_variants import block_variants, variant_address
    from .notation import NS

    expected = Counter(variant_address(v) for block in plan['blocks'] for v in block_variants(plan, block))
    visible = Counter()
    for root in roots:
        for unit in root.iter(NS+'g'):
            number = unit.get('data-print-measure')
            if number is None:
                continue
            for branch in unit.findall(NS+'g[@data-variant-source-measure]'):
                if branch.get('data-variant-canonical-measure') != number:
                    raise ValueError('变奏六线谱画在了错误的共用小节下方。')
                visible[int(number),int(branch.attrib['data-variant-source-measure']),
                        int(branch.attrib['data-variant-pass'])] += 1
    if visible != expected:
        raise ValueError('最终版面的变奏六线谱缺失、重复或遍次错误。')
    return [dict(canonical_measure=canonical, source_measure=source, occurrence=occurrence)
            for canonical, source, occurrence in sorted(visible)]


def verify_strums(roots,project):
    from .notation import NS
    from guitar_performance_actions import effective_actions
    events={e['id']:e for e in effective_actions(project['arrangements']['guitar']) if e['kind']=='strum'}
    count=0;notes=[]
    for root in roots:
        for tab in root.iter():
            if tab.get('data-shared-tab')!='true':continue
            ys=sorted(set(float(e.get('y1')) for e in tab.iter() if e.get('class')=='tab-string-line'))
            for g in tab.iter(NS+'g'):
                if g.get('data-action-kind')!='strum':continue
                event=events[g.get('data-action-id')];strings=event['strings']
                shaft=g.find(NS+"line[@class='strum-shaft']");head=g.find(NS+"polyline[@class='strum-head']")
                assert shaft is not None and head is not None and g.find(NS+'text') is None,'扫弦必须为实际跨弦箭头。'
                assert len(ys)==6 and g.get('data-direction')==event['direction'] and g.get('data-strings')==','.join(map(str,strings))
                tail,tip=(ys[max(strings)-1],ys[min(strings)-1]) if event['direction']=='down' else (ys[min(strings)-1],ys[max(strings)-1])
                assert abs(float(shaft.get('y1'))-tail)<.01 and abs(float(shaft.get('y2'))-tip)<.01,'扫弦方向或跨弦范围错误。'
                x=float(shaft.get('x1'));assert abs(x-float(shaft.get('x2')))<.01
                points=[tuple(map(float,p.split(','))) for p in head.get('points').split()]
                assert len(points)==3 and abs(points[1][0]-x)<.01 and abs(points[1][1]-tip)<.01
                assert points[0][0]<x<points[2][0] and all((p[1]-tip)*(1 if tip<tail else -1)>0 for p in (points[0],points[2]))
                rhythms=[e for e in tab if e.get('data-rhythm-tick')==str(event['start_tick'])]
                assert rhythms and any(abs(float(e.get('x1'))-x)<.01 for e in rhythms),'扫弦箭头偏离实际拍位。'
                count+=1;notes.extend(event['note_ids'])
    return {'passed':True,'arrows':count,'swept_note_references':len(notes),'direction_and_strings_read_from_actual_geometry':True}

def page_music_height(index):
    return PAGE_H - (72 if index == 0 else 22) - 16


def row_gap_limit(heights):
    # Absolute space for ordinary systems, proportional breathing room for tall multi-voice systems.
    return max(22 * 96 / 25.4, 0.45 * sum(heights) / len(heights))


def row_gap(page, heights):
    return (page_music_height(page) - sum(heights)) / max(1, len(heights) - 1)


def main():
    global PAGE_W
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source',type=Path);parser.add_argument('--output',type=Path)
    parser.add_argument('--reference-dir',type=Path,help='只读排版参考图片目录；不参与音乐或断行决策')
    parser.add_argument('--print-html',type=Path);parser.add_argument('--pdf',type=Path)
    parser.add_argument('--paper-width-mm',type=float,
                        help='固定纸张宽度，默认210毫米A4；每行统一时间比例，禁止自动加宽纸张。')
    parser.add_argument('--layout-only',action='store_true')
    parser.add_argument('--system-breaks',type=Path)
    args=parser.parse_args()
    if args.print_html:browser_render(args.print_html,args.pdf);return
    requested_paper_width=args.paper_width_mm
    if requested_paper_width is not None and not 210<=requested_paper_width<=600:raise ValueError('纸张宽度须在210至600毫米之间。')
    from PIL import Image,ImageStat
    from pypdf import PdfReader
    from .layout import original_parts,prepare_reference,reference_partition,make_reference_row,synchronize,NS,LYRIC_SIZE,TAB_SIZE,CHART_SCALE
    source=args.source.resolve();output=args.output.resolve()
    assert is_score_source(source, ROOT) and (output.is_relative_to(HTML/'output') or output.is_relative_to(HTML/'runtime'))
    assert not output.exists(),'请另用新目录，不能覆盖之前的样张。'
    output.mkdir(parents=True);evidence=output/'evidence';evidence.mkdir()
    references=sorted(p for p in args.reference_dir.resolve().iterdir() if p.suffix.lower() in ('.jpg','.jpeg','.png')) if args.reference_dir else []
    reference_hashes={str(p):sha(p) for p in references}
    if args.reference_dir:assert references,'指定参考目录中没有图片。'
    original_source=source
    project=json.loads((source/'project.json').read_text(encoding='utf-8'))
    form=project.get('guitar_performance_edition')
    # 直接重印旧复用谱也走与桌面相同的适配，再由轻量排版环境读取共同伴奏。
    plan_path=source/'guitar/repeat_plan.json'
    legacy_plan=json.loads(plan_path.read_bytes()) if plan_path.is_file() else {}
    packet=source/'printed_default_packet.json'
    verified_packet=False
    if packet.is_file():
        binding=json.loads(packet.read_bytes())
        verified_packet=(binding=={'project':sha(source/'project.json'),'route':sha(plan_path),
                                   'default_pdf':project['printed_default_source']['pdf']})
        if not verified_packet:raise ValueError('右手候选打印文件与默认谱绑定不符')
    if not verified_packet and (project.get('right_hand_selection') and (ROOT/'config/approved_guitar_grips.json').is_file() and (source/'selection_acceptance.json').is_file() or
            form and form.get('shared_original_picking')==1 or
            (any(group.get('variant_bars') for group in legacy_plan.get('repeat_groups',[]))
             and not (legacy_plan.get('prepared_harmony_digest') and
                      legacy_plan['prepared_harmony_digest']==project.get('harmony_v2',{}).get('digest'))) or
            form and not (source/'performance_voice.json').is_file() or
            not form and (source/'manifest.json').is_file()):
        import uuid
        from platform_runtime import MODEL_PYTHON
        adapted=output/'score_source' if output.is_relative_to(HTML/'runtime') else HTML/'runtime/form_adaptations'/uuid.uuid4().hex
        subprocess.run([str(MODEL_PYTHON),'-B',str(HTML/'scripts/prepare_print_source.py'),
                        '--source',str(source),'--output',str(adapted),*(['--layout-only'] if args.layout_only else [])],check=True)
        source=adapted
        project=json.loads((source/'project.json').read_bytes())
        form=project.get('guitar_performance_edition')
    if form and form.get('version')==1:
        from guitar_song_form import source_digest
        if form['source']==source_digest(project):
            from .performance import export
            from guitar_tab_marks import performance_print_view
            bars = json.loads((source/'guitar/repeat_plan.json').read_bytes())['actual_measure_timeline']
            form = performance_print_view(form, bars, project['arrangements']['guitar'])
            report=export(project,form,source,output,requested_paper_width,
                          reference_tempo_caption(project['accepted_vocal_project']))
            print(json.dumps({'pages':report['pages'],'printed_measures':report['printed_measures']}))
            return
    from .input import notation_source
    source,notation_upgraded=notation_source(source,output,project)
    voice=project['accepted_vocal_project'];guitar=project['arrangements']['guitar']
    units,charts,plan,source_hashes,markers=original_parts(source)
    from .chord_guides import prepare as prepare_guides
    guide_counts=prepare_guides(source/'project.json',evidence,units,charts,plan)
    for path in (source/'project.json',source/'guitar/repeat_plan.json',source/'guitar/score.html'):source_hashes[str(path)]=sha(path)
    from .subdivision_spacing import spread_subdivisions
    for u in units:
        prepare_reference(u,charts)
        timing=plan['actual_measure_timeline'][u['number']-1]
        spread_subdivisions(u,1920//timing['meter'][1])
    synchronize(units, reserve_internal_edges=True)
    args.paper_width_mm=requested_paper_width or 210.
    _,minimum_paper_width=proportional_paper_width(units,args.paper_width_mm)
    if args.paper_width_mm>600:raise ValueError(f'保持时间比例和可读字号至少需要{minimum_paper_width:.1f}毫米纸宽，超过600毫米上限。请先核对极短音符，本次没有改变它们。')
    PAGE_W=(args.paper_width_mm-2*SIDE_MM)*96/25.4
    # 以实际字形宽度选择行数；不以歌名、固定小节号或固定歌词规定断行。
    rows=None
    from .proportional import plan_rows
    flow_context={}
    system_breaks=args.system_breaks or original_source/'guitar/printed_system_breaks.json'
    if args.layout_only and system_breaks.is_file():
        saved=json.loads(system_breaks.read_bytes())
        if (saved.get('paper_width_mm')==args.paper_width_mm
                and saved.get('project_sha256')==sha(source/'project.json')
                and saved.get('route_sha256')==sha(source/'guitar/repeat_plan.json')):
            flow_context['system_breaks']=saved['measures']
            flow_context['system_heights']=saved.get('heights_px',[])

    planned=plan_rows(units,charts,PAGE_W,make_reference_row,LYRIC_SIZE,context=flow_context)
    save(evidence/'midbar_flow.json',flow_context.get('midbar_flow',[]))
    rows,spans,row_scales=planned
    from measure_row_policy import MINIMUM_NOTE_MM, require_three
    require_three([stop-start for start,stop in spans])
    from .vertical_geometry import arrange
    arrange(rows,spans,row_scales,units,charts,PAGE_W,make_reference_row)
    removable=[float(root.get('data-empty-tail',0))*font for (root,_,_),font in zip(rows,row_scales)]
    groups=[[u['number'] for u in units[a:b]] for a,b in spans]
    previous_heights=flow_context.get('system_heights',[])
    if groups==flow_context.get('system_breaks') and len(previous_heights)==len(rows):
        for i,((root,height,details),scale,old) in enumerate(zip(rows,row_scales,previous_heights)):
            # Keep already printed clearances within today's measured unoccupied area.
            used=min(removable[i], max(0., height*scale-old))
            rows[i]=(root,height-used/scale,details)
            removable[i]-=used
    page_layout=paginate([h*font for (_,h,_),font in zip(rows,row_scales)],page_music_height(0)-2,page_music_height(1)-2,removable)
    page_counts=[n for n,_,_ in page_layout]
    scale=min(row_scales)
    title=voice['title'].partition(' - ')[2] or voice['title'];artist=voice['title'].partition(' - ')[0];file_title=safe_title(title)
    capo=guitar['configuration'].get('capo_fret',0)
    key=voice['notation']['key']['jianpu_one'].replace('b','♭').replace('#','♯')
    shape_pc=(voice['notation']['key']['jianpu_one_pc']-capo)%12
    shape=('C','C♯','D','E♭','E','F','F♯','G','A♭','A','B♭','B')[shape_pc]
    tempo_caption=reference_tempo_caption(voice)
    if voice["timing"].get("listening_intro_caption"):
        intro_caption = "　·　" + voice["timing"]["listening_intro_caption"]
    else:
        intro_caption = ""
    meta=f'原调 1={key}　{meter_caption(voice)}　{tempo_caption}{intro_caption}　选用{shape}调指型　变调夹：{capo}品　纸张{args.paper_width_mm:g}×297mm'
    pages=[];layout_rows=[];roots=[];at=0;page_diagrams=[]
    notes=Counter();vocals=Counter();rhythms=Counter()
    for number,count in enumerate(page_counts,1):
        music=[];diagram_count=0
        for index in range(at,at+count):
            root,height,details=rows[index];a,b=spans[index];roots.append(root)
            row_scale=row_scales[index]
            height-=page_layout[number-1][2]*removable[index]/row_scale
            view=root.get('viewBox').split()
            root.set('viewBox',' '.join([*view[:3],str(height)]))
            horizontal_ratio=float(root.get('data-horizontal-ratio',1.))
            root.set('width',f'{PAGE_W:g}');root.set('height',f'{height*row_scale:g}');root.set('style',f'display:block;width:{PAGE_W:g}px;height:{height*row_scale:g}px')
            content=ET.tostring(root,encoding='unicode');(evidence/f'row_{index+1:02}.svg').write_text(content,encoding='utf-8')
            music.append('<div class="music-row">'+content+'</div>')
            n,v=collect_semantics(root);notes.update(n);vocals.update(v);rhythms.update(rhythm(root))
            diagram_count+=sum(e.get('data-inline-chart')=='true' for e in root.iter())
            lyric_sizes=sorted({round(float(t.get('font-size'))*row_scale*.75,2) for t in root.iter(NS+'text') if t.get('data-lyric-column') is not None})
            layout_rows.append({'lyric_sizes_pt':lyric_sizes,'row':index+1,'page':number,'bar_count':b-a,'source_measures':[u['number'] for u in units[a:b]],'display_measures':[u['display_number'] for u in units[a:b]],'height_pixels':height*row_scale,'chart_grid_width_mm':55*CHART_SCALE*row_scale*25.4/96,'font_points':row_scale*LYRIC_SIZE*.75,'horizontal_ratio':horizontal_ratio,'pixels_per_quarter':float(root.get('data-pixels-per-tick'))*480*row_scale*horizontal_ratio,'details':details,'continued_measure':root.get('data-fragment')=='true'})
        if number==1:heading='<header class="first"><h1>'+html.escape(title)+'</h1><div class="artist">'+html.escape(artist)+'</div><div class="meta">'+html.escape(meta)+'</div></header>'
        else:heading='<header class="continued"><span>'+html.escape(title)+'</span><span>吉他伴奏谱</span></header>'
        draft_caption='待校对自动草稿 · ' if project.get('automatic_draft') else ''
        gap_style = f' style="justify-content:flex-start;gap:{page_layout[number-1][1]:.6f}px"'
        pages.append('<section class="sheet">'+heading+'<div class="music"'+gap_style+'>'+''.join(music)+'</div><footer>'+draft_caption+str(number)+'</footer></section>')
        page_diagrams.append(diagram_count);at+=count
    expected_notes=Counter();expected_vocals=Counter();expected_rhythm=Counter();expected_cjk=Counter()
    for u in units:
        n,_=collect_semantics(u['tab']);expected_notes.update(n);expected_rhythm.update(rhythm(u['tab']))
        for alt in u.get('variants',[]):
            n,_=collect_semantics(alt['tab']);expected_notes.update(n);expected_rhythm.update(rhythm(alt['tab']))
        for layer in u['voices']:
            _,v=collect_semantics(layer);expected_vocals.update(v)
            for e in layer.iter(NS+'text'):expected_cjk.update(c for c in (e.text or '') if '\u4e00'<=c<='\u9fff')
    assert notes==expected_notes and vocals==expected_vocals and rhythms==expected_rhythm
    expected_actions=Counter();actual_actions=Counter()
    for u in units:
        expected_actions.update(actions(u['tab']))
        for a in u.get('variants',[]):expected_actions.update(actions(a['tab']))
    for r in roots:actual_actions.update(actions(r))
    assert actual_actions==expected_actions,'扫弦或合拨动作身份发生改变。'
    strum_check=verify_strums(roots,project)
    from guitar_technique_notation import verify_techniques
    from guitar_repeat_variants import printed_measure_sources
    technique_check=verify_techniques(roots,guitar,plan['actual_measure_timeline'],printed_measure_sources(plan))
    save(evidence/'technique_geometry_check.json',technique_check)
    if (guitar.get('default_right_hand_plan') or {}).get('version') == 2:
        from guitar_rhythm_beams import verify_action_rhythm
        strum_check['rhythm']=verify_action_rhythm(
            (line.attrib for root in roots for line in root.iter(NS+'line')),
            plan['actual_measure_timeline'],guitar)
    save(evidence/'strum_geometry_check.json',strum_check)
    actual_markers=Counter((e.get('data-print-marker'),int(e.get('data-first')),int(e.get('data-last'))) for r in roots for e in r.iter() if e.get('data-print-marker'))
    assert actual_markers==Counter((m['kind'],m['first'],m['last']) for m in markers),'最终反复符号缺失或重复。'
    diagram_count=verify_charts(units,roots)
    verified_variants=verify_variant_branches(roots,plan)
    guide=json.loads((evidence/'左手参考图.json').read_bytes())
    checked_marks=verify_tab_marks(roots,units,plan,guide)
    expected_attacks=sum(sum(1 for node in root.iter(NS+'g') if node.get('data-note-id')
                             and node.get('data-continuation')!='true') for root in roots)
    if checked_marks != expected_attacks:
        raise ValueError('有六线谱起音不在已核验的小节或变奏分支中。')
    save(evidence/'notation_binding_check.json',{'passed':True,'tab_marks':sum(notes.values()),'tab_attack_glyphs_checked':checked_marks,'vocal_glyph_parts':sum(vocals.values()),'rhythm_marks':sum(rhythms.values()),'action_marks':sum(actual_actions.values()),'layout_id':'guitar-accompaniment-v1','layout_approved':True,'inline_diagrams':diagram_count,'strum_arrows_checked':strum_check['arrows'],'explicit_variant_bars':sum(len(u.get('variants',[])) for u in units),'diagram_geometry_and_finger_positions_preserved':True,'navigation_markers_preserved':True,'variant_count':sum(len(u.get('variants',[])) for u in units)})
    styles='''@page{size:A4 portrait;margin:0}*{box-sizing:border-box}body{margin:0;font-family:"Microsoft YaHei",sans-serif;color:#111;background:#eee}.sheet{width:210mm;height:297mm;padding:var(--paper-padding);background:#fff;display:flex;flex-direction:column;break-after:page;overflow:hidden}.sheet:last-child{break-after:auto}header{flex:none}header.first{height:72px}h1{font-family:SimSun,"Microsoft YaHei",serif;font-size:27px;line-height:30px;text-align:center;letter-spacing:5px;font-weight:600;margin:0}.artist{text-align:center;font-family:SimSun,serif;font-size:15px;line-height:21px}.meta{font-size:11.5px;line-height:21px;white-space:nowrap}.continued{height:22px;font-size:10px;display:flex;justify-content:space-between;align-items:start;color:#333}.music{flex:1;min-height:0;display:flex;flex-direction:column;justify-content:space-between}.music-row{flex:none;margin:0;padding:0;break-inside:avoid}footer{flex:0 0 16px;height:16px;text-align:center;line-height:16px;font-family:Arial;font-size:11px}@media screen{.sheet{margin:16px auto;box-shadow:0 2px 10px #0002}}@media print{body{background:white}.sheet{margin:0;box-shadow:none}}'''
    styles+=f':root{{--paper-padding:{TOP_MM:g}mm {SIDE_MM:g}mm {BOTTOM_MM:g}mm}}'
    styles=styles.replace('size:A4 portrait' ,f'size:{args.paper_width_mm:g}mm 297mm').replace('width:210mm',f'width:{args.paper_width_mm:g}mm')
    print_html=output/'吉他伴奏谱_参考弹唱版式.html'
    print_html.write_text('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>'+html.escape(title)+' · 吉他伴奏谱</title><style>'+styles+'</style><body>'+''.join(pages)+'</body></html>',encoding='utf-8')
    pdf=output/f'{file_title}_吉他伴奏谱_参考版式.pdf'
    env={**os.environ,'PYTHONIOENCODING':'utf-8','PYTHONDONTWRITEBYTECODE':'1'}
    result=subprocess.run([str(PRINT_PYTHON),'-B','-m','printing.engine','--print-html',str(print_html),'--pdf',str(pdf)],capture_output=True,text=True,encoding='utf-8',errors='replace',env=env,cwd=str(HTML))
    (evidence/'chrome_print.txt').write_text(result.stdout+result.stderr,encoding='utf-8')
    if result.returncode:
        raise ValueError('浏览器排版检查未通过：'+(result.stderr or result.stdout).strip()[-4000:])
    first_page_text=PdfReader(pdf).pages[0].extract_text() or ''
    assert ''.join(tempo_caption.split()) in ''.join(first_page_text.split()),'吉他PDF参考速度与工程不一致。'
    reader=PdfReader(str(pdf));assert len(reader.pages)==len(page_counts)
    # Noto CJK 的 Type 3 字体可从 ToUnicode 正确读回；pypdf 在部分映射上会漏字。
    import pypdfium2 as pdfium
    actual_cjk=Counter()
    with pdfium.PdfDocument(str(pdf)) as document:
        for i in range(len(document)):
            pg=document[i]
            try:
                tp=pg.get_textpage()
                try:actual_cjk.update(c for c in tp.get_text_bounded() if '\u4e00'<=c<='\u9fff')
                finally:tp.close()
            finally:pg.close()
    missing={c:n-actual_cjk[c] for c,n in expected_cjk.items() if actual_cjk[c]<n}
    if missing:
        raise ValueError('吉他 PDF 未读回全部歌词：'+str(missing))
    for page in reader.pages:
        assert abs(float(page.mediabox.width)-args.paper_width_mm*72/25.4)<2 and abs(float(page.mediabox.height)-841.89)<2
        for ref in page['/Resources'].get('/Font',{}).get_object().values():
            f=ref.get_object();desc=f.get('/DescendantFonts',[])
            for entry in ([v.get_object() for v in desc] or [f]):
                if entry.get('/Subtype')=='/Type3':continue
                fd=entry.get('/FontDescriptor');assert fd and any(k in fd.get_object() for k in ('/FontFile','/FontFile2','/FontFile3'))
    images=output/'JPG';images.mkdir()
    import pypdfium2 as pdfium
    document=pdfium.PdfDocument(str(pdf));image_paths=[]
    try:
        for index in range(len(document)):
            page=document[index];bitmap=page.render(scale=300/72)
            target=images/f'{file_title}_吉他伴奏谱_{index+1:02}.jpg'
            bitmap.to_pil().convert('RGB').save(target,format='JPEG',quality=95,optimize=True,dpi=(300,300))
            bitmap.close();page.close();image_paths.append(target)
    finally:document.close()
    (evidence/'pdf_to_jpg.txt').write_text('PDFium直接逐页渲染最终PDF，300 DPI，JPEG质量95。\n',encoding='utf-8')
    assert len(image_paths)==len(page_counts)
    for p in image_paths:
        with Image.open(p) as im:assert im.width>2400 and im.height>3400 and ImageStat.Stat(im.convert('L')).stddev[0]>5
    archive=output/f'{file_title}_吉他伴奏谱_参考版式_JPG.zip'
    with zipfile.ZipFile(archive,'w',compression=zipfile.ZIP_STORED) as z:
        for p in image_paths:z.write(p,arcname=p.name)
    with zipfile.ZipFile(archive) as z:
        assert z.testzip() is None
        for p in image_paths:assert hashlib.sha256(z.read(p.name)).hexdigest()==sha(p)
    for path,value in {**source_hashes,**reference_hashes}.items():assert sha(Path(path))==value,path
    verification={'checked_at':datetime.now(timezone(timedelta(hours=8))).isoformat(),'passed':True,'source_project':str(original_source/'project.json'),'performance_project':str(source/'project.json'),'legacy_notation_upgraded':notation_upgraded,'reference_images':reference_hashes,'pages':len(page_counts),'rows':len(rows),'rows_per_page':list(page_counts),'bars_per_row':[r['bar_count'] for r in layout_rows],
        'layout':'行内指型图、上方六线谱、下方演唱简谱及歌词','lyric_font_points':scale*LYRIC_SIZE*.75,'tab_font_points':scale*TAB_SIZE*.75,'chord_grid_width_mm':55*CHART_SCALE*min(row_scales)*25.4/96,'paper':f'{args.paper_width_mm:g}×297毫米','paper_width_mm':args.paper_width_mm,'paper_width_automatically_selected':requested_paper_width is None,'minimum_readable_paper_width_mm':minimum_paper_width,'margin_mm':{'horizontal':5,'vertical':7.5},'dpi':300,
        'printed_measures':len(units),'source_full_measures':len(plan['actual_measure_timeline']),'tab_marks':sum(notes.values()),'vocal_glyph_parts':sum(vocals.values()),'rhythm_marks':sum(rhythms.values()),'source_chinese_glyphs':sum(expected_cjk.values()),'source_lyrics_no_missing':not missing,
        'layout_id':'guitar-accompaniment-v1','layout_approved':True,'inline_diagrams':diagram_count,'explicit_variant_bars':sum(len(u.get('variants',[])) for u in units),'page_diagram_counts':page_diagrams,'unique_grips':len(charts),'meter_changes':[{'source_measure':u['number'],'display_measure':u['display_number'],'meter':u['meter']} for u in units if u['show_meter']],'repeat_markers':markers,'source_hashes':source_hashes,
        'pdf_fonts_embedded':True,'jpg_zip_matches':True,'music_reanalysed':False,'music_rearranged':False,'horizontal_time_layout':'shared_beat_columns_with_local_subdivision_spacing','time_scale_scope':'one_scale_per_row','minimum_onset_spacing_mm':MINIMUM_NOTE_MM,'minimum_bars_per_row':3,'target_minimum_bars_per_row':3,'rows_below_three':[r['row'] for r in layout_rows if r['bar_count']<3],'vocal_spacing':'same_beat_and_subdivision_columns_on_all_staves','pixels_per_quarter_by_row':[r['pixels_per_quarter'] for r in layout_rows],'row_end_whitespace_preserved':planned is None,'row_alignment':('justify_complete_nonfinal_rows' if planned is not None else 'reference_partition'),'midbar_continuations':flow_context.get('midbar_flow',[]),'physical_print_tested':False,'specific_output_approved':False,'needs_visual_review':True,'layout_rows':layout_rows,'output_pdf':pdf.name,'jpg_zip':archive.name}
    verification['left_hand_guide_counts']=guide_counts
    verification['strums']=strum_check
    verification['techniques']=technique_check
    verification['verified_variant_visits']=verified_variants
    save(output/'verification.json',verification)
    index='<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>'+html.escape(title)+' · 参考弹唱版式</title><style>body{font:16px/1.7 Microsoft YaHei,sans-serif;max-width:1000px;margin:24px auto;padding:0 16px;background:#f0f1f2;color:#203345}a{color:#166b62}img{display:block;width:100%;margin:20px 0;box-shadow:0 2px 8px #0002}</style><h1>'+html.escape(title)+' · 吉他伴奏谱</h1><p>默认吉他弹唱排版：行内指型图在上，六线谱居中，演唱简谱和歌词在下。'+str(len(page_counts))+'页，原音乐与默认右手不变。</p><p><a href="'+pdf.name+'">打开PDF</a>　<a href="'+archive.name+'">下载逐页JPG</a></p>'+''.join('<a href="JPG/'+p.name+'"><img src="JPG/'+p.name+'" alt="第'+str(i)+'页"></a>' for i,p in enumerate(image_paths,1))
    (output/'index.html').write_text(index,encoding='utf-8')
    print(json.dumps({k:verification[k] for k in ('pages','rows','rows_per_page','bars_per_row','lyric_font_points','chord_grid_width_mm','inline_diagrams')},ensure_ascii=False))

if __name__=='__main__':main()
