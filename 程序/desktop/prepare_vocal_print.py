"""从最终伴奏工程读取同一份人声，生成独立简谱打印页，不重新分析歌曲。"""
import argparse
from collections import Counter
import hashlib
import html
import json
from pathlib import Path
import sys
from xml.etree import ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'tools'))
sys.path.insert(0, str(ROOT / 'HTML'))
from printing.notation import warp
from printing.barlines import replace_vocal_barlines
from workspace_location import is_score_source
from score_export import printed_lyric_cues, read_json
from accompaniment_export import tick_x, vocal_row
from beat_phase_alignment import display_measure
from tempo_display import opening_meter, reference_tempo_caption, reviewed_tempo_text


def lyric_review_rows(vocal):
    chars = vocal.get('lyrics', {}).get('characters', [])
    sung = {event.get('lyric_index') for event in vocal.get('events', [])}
    sung.update(c['character_index'] for c in vocal.get('unpitched_lyric_cues', []))
    groups = []
    for pos, char in enumerate(chars):
        if char['index'] in sung or char.get('human_review', {}).get('status') in ('user_confirmed_elided','sustained_with_previous'):
            continue
        if groups and groups[-1][-1] == pos - 1 and char['line_index'] == chars[pos - 1]['line_index']:
            groups[-1].append(pos)
        else:
            groups.append([pos])
    rows = []
    for group in groups:
        start, end = group[0], group[-1] + 1
        line = chars[start]['line_index']
        def text_on_line(values):
            return ''.join(c['text'] for c in values if c['line_index'] == line)
        prefix = html.escape(text_on_line(chars[max(0, start-5):start]))
        missing = html.escape(text_on_line(chars[start:end]))
        suffix = html.escape(text_on_line(chars[end:end+5]))
        rows.append(f'<section class="music-row">歌词第 {line+1} 行 · {prefix}<b>【{missing}】</b>{suffix}</section>')
    if rows:
        rows[0] = rows[0].replace('<section class="music-row">', '<section class="music-row"><h3>这些歌词还没找到对应的音符</h3><p>【 】标出要对照原唱听的字。括号前后的词帮你找到这一句。</p>', 1)
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    source = args.source.resolve()
    output = args.output.resolve()
    if not is_score_source(source, ROOT) or not output.is_relative_to(ROOT / 'HTML/runtime'):
        raise ValueError('打印来源必须在本工程中，工作文件必须在HTML/runtime中。')
    output.mkdir(parents=True, exist_ok=False)
    original = source.read_bytes()
    project = read_json(source)
    from listening_meter_projection import project_score
    from listening_score_decisions import apply_decisions
    if 'vocal_cleanup_v38' in project['accepted_vocal_project']:
        from vocal_cleanup_v38 import verify_music
        verify_music(project['accepted_vocal_project'])
    else:
        project_score(project)
        apply_decisions(project)
    from guitar_instrumental_expression import reference_vocal
    vocal = reference_vocal(project['accepted_vocal_project'],project['arrangements']['guitar'])
    draft_caption = '待校对自动草稿 · ' if project.get('automatic_draft') else ''
    rows = []
    glyphs = Counter()
    total=vocal['statistics']['measure_count']
    reviewed = vocal.get('first_source_meter_correction', {}).get('listening_sections')
    timeline = vocal['timing'].get('measure_timeline', [])
    reviewed = reviewed or any(b.get('unmetered_intro') for b in timeline)
    from measure_row_policy import plan_measure_rows,require_three,RowSpaceError
    from printing.vocal_columns import vocal_columns,fit_vocal_columns

    def add_cues(scene,first):
        for number,box in scene.measure_boxes.items():
            if timeline:
                expression=reviewed_tempo_text(vocal,timeline[number-1])
                if expression:
                    scene.text(box['x']+12,40,expression,17,anchor='start')
            if not vocal.get('unpitched_lyric_cues'):
                continue
            if timeline:
                start, end = (timeline[number-1][k] for k in ('start_tick','end_tick'))
            else:
                length = vocal['statistics']['bar_ticks']
                start, end = (number-1)*length, number*length
            for cue in printed_lyric_cues(vocal,start,end):
                x = tick_x(box,cue['start_tick']-start)
                scene.text(x,40,cue['text']+'（'+cue['label']+'）',17,'#47616e')
                scene.line(x,45,x,59,'#82929d',1)
        if reviewed:
            for number,box in scene.measure_boxes.items():
                if number==first:continue
                bar=timeline[number-1]
                if bar['meter']!=timeline[number-2]['meter'] or bar.get('unmetered_intro')!=timeline[number-2].get('unmetered_intro'):
                    scene.text(box['x']+12,18,'引子' if bar.get('unmetered_intro') else '/'.join(map(str,bar['meter']))+' 拍',16)

    # Measure each bar at the final font size. Sparse neighbours can share the
    # line with a busy bar; spare space is not multiplied by the busiest beat.
    paper_width,inset,compact=1350.,28.,False
    from printing.lyric_fit import NORMAL_PT,fit_lyric_rows
    def prepared_scene(a,b,points):
        scene=vocal_row(vocal,a+1,b,single_line=True)
        add_cues(scene,a+1)
        size=points*25.4/72*1350/190
        scene.items=[(*item[:4],size,*item[5:]) if item[0]=='text' and item[2]==171 else item for item in scene.items]
        return scene

    def fit(a,b,points):
        positions=vocal_columns(prepared_scene(a,b,points),compact=compact)
        need=max(positions.values())-min(positions.values())
        return points if need<=paper_width-2*inset else None

    for physical_width,physical_height,compact in [(210,297,False),(210,297,True)]:
        inset=12 if compact else 28
        paper_width=1350*(physical_width-(8 if compact else 20))/190
        if compact:
            path=fit_lyric_rows(total,fit)
        else:
            def normal(a,b):
                value=fit(a,b,NORMAL_PT)
                return None if value is None else (value,0.)
            try:path=plan_measure_rows(total,normal)
            except RowSpaceError:continue
        break
    counts=[b-a for a,b,_ in path]
    require_three(counts)
    for a,b,points_size in path:
        first,last=a+1,b
        scene=prepared_scene(a,b,points_size)
        points=vocal_columns(scene,compact=compact)
        svg = scene.svg()
        xml = ET.fromstring(svg)
        from score_follow_capture import mark_vocal
        mark_vocal(xml, scene, timeline, vocal['statistics']['bar_ticks'])
        edges = {x for box in scene.measure_boxes.values() for x in (box['x'], box['x'] + box['width'])}
        replace_vocal_barlines(xml, sorted(edges))
        # 各行使用相同纸宽。只移动各拍的横坐标，字形和上下距离沿用原图。
        xml=warp(xml,fit_vocal_columns(points,paper_width-2*inset,inset))
        # 密集短音的第三条减时线靠近歌词上沿。歌词和延长线一起下移，
        # 让打印程序按新的实际墨迹边界计算行高和分页。
        for element in xml.iter():
            if ((element.tag.endswith('}text') and element.get('y')=='171')
                    or (element.tag.endswith('}line') and element.get('y1')==element.get('y2')=='177')):
                element.set('transform','translate(0 7)')
        height=xml.get('viewBox').split()[-1]
        xml.set('viewBox',f'0 0 {paper_width} {height}')
        xml.set('width',str(paper_width))
        xml.set('style','display:block;width:100%;height:auto')
        svg=ET.tostring(xml,encoding='unicode')
        for e in xml.iter():
            if e.tag.endswith('}text'):
                glyphs.update(c for c in ''.join(e.itertext()) if '\u4e00' <= c <= '\u9fff')
        label = display_measure(vocal, first)
        if first != last:
            label = '第' + label + '—' + display_measure(vocal, last) + '小节'
        elif label != '弱起':
            label = '第' + label + '小节'
        if reviewed:
            bar = timeline[first-1]
            if bar.get('unmetered_intro'):
                label = '引子'
            elif first == 1 or timeline[first-2]['meter'] != bar['meter'] or timeline[first-2].get('unmetered_intro'):
                label += '　' + '/'.join(map(str,bar['meter'])) + ' 拍'
        rows.append('<section class="music-row"><div class="measure-label">' + label + '</div>' + svg + '</section>')
    music_row_count = len(rows)
    review_rows = lyric_review_rows(vocal)
    for review_row in review_rows:
        text = ''.join(ET.fromstring(review_row).itertext())
        glyphs.update(c for c in text if '\u4e00' <= c <= '\u9fff')
    rows.extend(review_rows)
    title = vocal['title']
    meter = opening_meter(vocal)
    key = vocal['notation']['key']['jianpu_one'].replace('b', '♭').replace('#', '♯')
    metadata = '1=' + key + f'　{meter[0]}/{meter[1]}　{reference_tempo_caption(vocal)}'
    if vocal['timing'].get('listening_intro_caption'):
        metadata += '　·　' + vocal['timing']['listening_intro_caption']
    heading = '<h1>' + html.escape(title) + ' · 简谱</h1><p>' + html.escape(metadata) + '</p>'
    continued = '<p class="continued">' + html.escape(title) + ' · 简谱（续）</p>'
    css = """@page{size:A4 portrait;margin:0}*{box-sizing:border-box}body{margin:0;color:#111;font-family:"Microsoft YaHei",sans-serif}.sheet{width:210mm;height:297mm;padding:10mm;display:flex;flex-direction:column;break-after:page;overflow:hidden}.sheet:last-child{break-after:auto}header{flex:none}h1{font-size:23px;text-align:center;margin:0 0 8px}header p{font-size:13px;margin:0 0 10px}.continued{font-size:12px}main{flex:1;min-height:0;display:flex;flex-direction:column;gap:12px}.music-row{flex:none;break-inside:avoid}.measure-label{font-size:10px;color:#444;margin-bottom:2px}svg{display:block;width:100%;height:auto}footer{flex:none;text-align:center;height:16px;font:11px/16px Arial}@media screen{body{background:#eee}.sheet{background:white;margin:16px auto;box-shadow:0 1px 10px #0002}}"""
    if compact:
        css+=f'@page{{size:{physical_width}mm {physical_height}mm}}.sheet{{width:{physical_width}mm;height:{physical_height}mm;padding-left:4mm;padding-right:4mm}}#vocal-rows{{width:{physical_width-8}mm!important}}'
    page = output / '简谱.html'
    page.write_text('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>' + html.escape(title) + ' · 简谱</title><style>' + css + '</style><body><template id="first-header">' + heading + '</template><template id="continued-header">' + continued + '</template><div id="vocal-rows" style="width:190mm">' + ''.join(rows) + '</div></body></html>', encoding='utf-8')
    manifest = {'title': title, 'draft_caption': draft_caption, 'rows': len(rows), 'bars_per_row': counts, 'lyric_point_sizes_by_system':[points for _,_,points in path], 'music_rows': music_row_count, 'review_rows': len(review_rows), 'source': str(source), 'source_sha256': hashlib.sha256(original).hexdigest(), 'chinese_glyphs': dict(glyphs), 'html': str(page), 'music_reanalysed': False}
    (output / 'source.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding='utf-8')
    if source.read_bytes() != original:
        raise ValueError('排版期间源工程发生变化。')


if __name__ == '__main__':
    main()
