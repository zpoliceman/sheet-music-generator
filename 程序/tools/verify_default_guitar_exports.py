"""只读指定曲库工程，在临时目录分别运行两条 PDF 路线、编辑器回读与吉他音频导出。"""
from argparse import ArgumentParser
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

import numpy as np
import soundfile as sf

from accompaniment_export import synthesize
from frozen_phrase_reading import frozen_plan
from guitar_performing_score import build
from guitar_performance_actions import validate_effective_bindings
from guitar_variable_repeat import measure_timeline, build_repeat_plan
from harmonic_drum_adaptive import refresh_shared, print_cache_dirs, replay_evidence
from instrumental_finalization_v2 import bind_print_voice
from instrumental_rhythm_v2 import prepare_default_instrumentals
from listening_meter_projection import project_score
from listening_score_decisions import apply_decisions
from printed_guitar_baseline import editor_project, extract, file_hash
from score_audio_delivery import deliver, expanded_notes, performance_dynamics
from guitar_pattern_performance import performance_notes
from test_harmony_v2_round1 import library_sources, load_source

HTML = Path(__file__).resolve().parents[1]/'HTML'
sys.path.insert(0,str(HTML))
from scripts.prepare_print_source import draw_saved_route
from printing.performance_voice import original_layers
from approved_guitar_arrangement import apply as prepare_grips


def save(path, data):
    path.write_text(json.dumps(data,ensure_ascii=False),'utf8')


def peak(path):
    with sf.SoundFile(path) as reader:
        value = max(float(np.abs(chunk).max()) for chunk in reader.blocks(32768,dtype='float32'))
    if not 0 < value <= .92:
        raise ValueError(f'无声或削波 {path} {value}')
    return round(value,5)


def actions(notes):
    return sorted((n['start_tick'],n['end_tick'],n['string'],n['pitch_midi'],n['velocity'])
                  for n in notes if n.get('default_action_id'))


def verify_printed_sweeps(pdf,output,project,kind,review_dir):
    """从实际谱行逐一查找器乐箭头，再从最终 PDF 测量相邻可见字的墨迹范围。"""
    import re
    import pypdfium2 as pdfium
    actions = [e for e in project['arrangements']['guitar'].get('default_pattern_actions',())
               if e.get('source_scope')=='instrumental']
    if not actions and not project['arrangements']['guitar'].get('instrumental_techniques'):
        return {}
    bars = measure_timeline(project)
    if kind=='plain':
        text = ''.join(p.read_text('utf8') for p in sorted((output/'evidence').glob('row_*.svg')))
        arrows = re.findall(r'data-action-id="([^"]+)"',text)
        wanted = [e['id'] for e in actions]
    else:
        text = (output/'吉他弹唱反复谱.html').read_text('utf8')
        arrows = re.findall(r'data-default-sweep="([^"]+)"',text)
        wanted = [f"{e['measure']}/{e['start_tick']-bars[e['measure']-1]['start_tick']}" for e in actions]
    missing = set(wanted)-set(arrows)
    if missing:
        raise ValueError(f'纸面器乐箭头缺失 {sorted(missing)[:3]}')
    issues = []
    checked = 0
    with pdfium.PdfDocument(str(pdf)) as doc:
        for i in range(len(doc)):
            page = doc[i]
            layer = page.get_textpage()
            boxes = []
            for j in range(layer.count_chars()):
                char = layer.get_text_range(j,1)
                if not char.strip():
                    continue
                x,y,r,t = layer.get_charbox(j)
                if x>=r or y>=t:
                    continue
                boxes.append((x,y,r,t,char))
            checked += len(boxes)
            active = []
            for x,y,r,t,char in sorted(boxes):
                active = [b for b in active if b[2]>x]
                for l,b,right,top,other in active:
                    if (min(r,right)-x > .2*min(r-x,right-l) and
                            min(t,top)-max(b,y) > .3*min(t-y,top-b)):
                        issues.append((i+1,round(x,1),round(y,1),other,char))
                active.append((x,y,r,t,char))
            if review_dir:
                review_dir.mkdir(parents=True,exist_ok=True)
                bmp = page.render(scale=1.65)
                bmp.to_pil().save(review_dir/f'{kind}-{i+1}.png')
                bmp.close()
                for x,y,r,t,char in boxes:
                    if char not in ('H','P','S') or not 3 < t-y < 6:
                        continue
                    # Render a local staff directly from the PDF for manual inspection.
                    crop=(max(0,x-80),max(0,y-49),max(0,page.get_width()-r-80),max(0,page.get_height()-t-25))
                    bmp=page.render(scale=5,crop=crop)
                    bmp.to_pil().save(review_dir/f'{kind}-{i+1}-{char}-{round(x)}-{round(y)}.png')
                    bmp.close()
            layer.close()
            page.close()
    if not checked or issues:
        raise ValueError(f'PDF 文字范围检查异常 {len(issues)} {issues[:10]}')
    return dict(instrumental_arrows=len(wanted),printed_characters=checked,text_collisions=len(issues))


def check_route(p, route, parent, kind, review_dir=None):
    project = deepcopy(p)
    project.pop('guitar_performance_edition',None)
    bars = measure_timeline(project)
    source = parent/'prepared'
    output = parent/'printed'
    (source/'guitar').mkdir(parents=True)
    form = build(project)
    if kind == 'form':
        if not form:
            raise ValueError('未能生成演奏表')
        project['guitar_performance_edition'] = form
        plan = {'actual_measure_timeline':bars}
        prepare_grips(project)
        save(source/'performance_voice.json',original_layers(project,bars))
    else:
        plan = frozen_plan(project,route if route and route.get('blocks') else build_repeat_plan(project),
                           performance_groups=form['picking_sections'] if form else [])
        plan['prepared_harmony_digest'] = project['harmony_v2']['digest']
        prepare_grips(project)
        (source/'guitar/score.html').write_text('<!doctype html><title>只读排版数据</title>',encoding='utf-8')
        draw_saved_route(project,plan,source)
    save(source/'project.json',project)
    save(source/'guitar/repeat_plan.json',plan)
    subprocess.run([sys.executable,'-B','-X','utf8','-m','printing.engine','--source',str(source),
                    '--output',str(output)],cwd=HTML,check=True,stdout=subprocess.DEVNULL)
    report = json.loads((output/'verification.json').read_bytes())
    layout = 'guitar-performing-form-v1' if kind=='form' else 'guitar-accompaniment-v1'
    if not report['passed'] or report['layout_id'] != layout:
        raise ValueError('实际打印路径不符')
    if json.loads((output/'evidence/text_collision_check.json').read_bytes())['issues']:
        raise ValueError('打印出现文字碰撞')
    pdf = output/report['output_pdf']
    verified = verify_printed_sweeps(pdf,output,project,kind,review_dir)
    voice = project['accepted_vocal_project']
    save(parent/'身份.json',dict(pdf=file_hash(pdf),pages=report['pages'],song=voice['title']))
    baseline = extract(parent,pdf)
    editor = editor_project(parent,baseline,prepared_project=project)['arrangements']['guitar']
    validate_effective_bindings(editor)
    def transitions(g):
        return [(t['start_tick'], t['target_tick'], t['kind'], t['string'], t['from_fret'], t['to_fret'],
                 t['from_finger'], t['to_finger']) for t in g.get('instrumental_techniques', ())]
    if transitions(editor) != transitions(project['arrangements']['guitar']):
        raise ValueError('编辑工程技巧与印前工程不符')
    notes = expanded_notes(project,print_plan=plan)
    audition = performance_dynamics(editor,performance_notes(editor))
    def legato(ns):
        return [(n['start_tick'],n['string'],n['legato_in'],n['velocity']) for n in ns if n.get('legato_in')]
    if len(legato(notes))!=len(transitions(editor)) or legato(notes)!=legato(audition):
        raise ValueError('网页与成品的连音拍位、技巧或力度不符')
    if not actions(notes) or actions(notes)!=actions(audition):
        raise ValueError('网页与正式谱默认动作的实响时间、弦音或力度不符')
    wav = parent/'preview.wav'
    synthesize(wav,editor,voice)
    files = deliver(project,parent/'audio','stage2',guitar_only=True,print_plan=plan)
    return dict(pages=report['pages'],measures=report['printed_measures'],arrows=report['strums']['arrows'],
                **report['strums']['rhythm'],notes=len(notes),default_notes=len(actions(notes)),
                techniques=report['techniques'],midi_checked=True,
                wav_peak=peak(wav),mp3_peak=peak(files['guitar_audio']),**verified)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('titles',nargs='+',help='曲库中的歌名，可含歌手前缀')
    parser.add_argument('--full-score',action='store_true',help='核对完整工程的 MusicXML、网页、反复谱和音频导出')
    parser.add_argument('--review-dir',type=Path,help='临时保留 PDF 逐页渲染图，供目视复核')
    args = parser.parse_args()
    sources = library_sources()
    for title in args.titles:
        path, = [path for song,path in sources.items() if title in (song,song.partition(' - ')[2])]
        project,route = load_source(path)
        voice = project['accepted_vocal_project']
        native = voice['timing'].get('measure_timeline',[])
        project['shared_analysis'] = refresh_shared(project['shared_analysis'],voice,print_cache_dirs(path.parent))
        evidence = replay_evidence(project['shared_analysis'],voice)
        project_score(project)
        apply_decisions(project)
        prepare_default_instrumentals(project,source_dir=path.parent,voice_policy_version='3.2',
            repeat_plan={**(route or {}),'instrumental_source_timeline':native})
        if args.full_score:
            from export_timing_revision import _export_project_revision
            bind_print_voice(project,path,file_hash(path),path.parent/'guitar/repeat_plan.json',
                             harmony_evidence=evidence)
            with TemporaryDirectory(dir=HTML/'runtime',prefix='stage2_check_') as d:
                acceptance = Path(d)/'guitar_readability_acceptance.json'
                try:
                    _export_project_revision(project,Path(d),['guitar'])
                except ValueError:
                    if acceptance.is_file():
                        print(title,acceptance.read_text('utf8')[:5000],file=sys.stderr)
                    raise
                report = json.loads(acceptance.read_bytes())
                audio={f.relative_to(d).as_posix():peak(f) for f in Path(d).rglob('*.wav')}
                print(title,report['valid'],report['artifacts']['selected_action_artifacts'],audio,flush=True)
            continue
        for kind in ('plain','form'):
            with TemporaryDirectory(dir=HTML/'runtime',prefix='stage2_check_') as d:
                result = check_route(project,route,Path(d),kind,args.review_dir/path.parents[2].name
                                     if args.review_dir else None)
            print(json.dumps(dict(title=title,route=kind,**result),ensure_ascii=False),flush=True)


if __name__ == '__main__':
    main()
