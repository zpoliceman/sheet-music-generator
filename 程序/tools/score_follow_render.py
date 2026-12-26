"""Replay into an isolated runtime directory. Never print into the library."""
import json
import os
from pathlib import Path
import subprocess
import sys
import runpy
from hashlib import sha256
from io import BytesIO

import pypdfium2 as pdfium
from PIL import Image

PROGRAM = Path(__file__).resolve().parents[1]
HTML = PROGRAM/'HTML'
RUNTIME = HTML/'runtime'
SCALE = 240/72
MAX_BYTES = 512*1024


def pixels(doc, index):
    page = doc[index]
    bitmap = page.render(scale=SCALE)
    try:
        return bitmap.to_pil().convert('RGB')
    finally:
        bitmap.close()
        page.close()


def encode(image):
    stream = BytesIO()
    image.save(stream, format='WEBP', lossless=True, method=4)
    data = stream.getvalue()
    if not 0 < len(data) <= MAX_BYTES:
        raise ValueError(f'无损 WebP 超出单页限制 {len(data)}')
    return data


def render(pdf, folder, expected):
    doc = pdfium.PdfDocument(str(pdf))
    pages = []
    try:
        if not expected or len(doc) != expected:
            raise ValueError('正式页数不符')
        for i in range(len(doc)):
            w,h = doc.get_page_size(i)
            image = pixels(doc,i)
            if min(w,h) <= 0 or image.width < w*SCALE or image.height < h*SCALE:
                raise ValueError('页面尺寸无效')
            data = encode(image)
            digest = sha256(data).hexdigest()
            name = f'p{i+1:03d}-{digest[:8]}.webp'
            (folder/name).write_bytes(data)
            pages.append(dict(page=i+1,width_mm=w*25.4/72,height_mm=h*25.4/72,
                              width_px=image.width,height_px=image.height,image=name,sha256=digest))
    finally:
        doc.close()
    return pages


def replay(source, part, work, font_dir=None):
    work = work.resolve()
    if not work.is_relative_to(RUNTIME.resolve()) or work==RUNTIME.resolve():
        raise ValueError('打印临时目录必须在 HTML/runtime 下')
    work.mkdir(exist_ok=True,parents=True)
    dest = work/part
    def run(*args,printing=False):
        from platform_runtime import PRINT_PYTHON
        if font_dir and os.name=='nt' and args[0]!='-c':
            args=(Path(__file__).with_name('score_follow_font.py').resolve(),Path(font_dir).resolve(),
                  *(args[1:] if args[0]=='-m' else args))
        python = PRINT_PYTHON if printing and sys.platform.startswith('linux') else sys.executable
        env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1')
        if printing and sys.platform.startswith('linux') and args[0]=='-m':
            # The performance edition imports music analysis during printing.
            import sysconfig
            site = 'lib/python%d.%d/site-packages' % sys.version_info[:2]
            env['PYTHONPATH']=os.pathsep.join(filter(None,[env.get('PYTHONPATH'),
                str(PRINT_PYTHON.parents[1]/site),sysconfig.get_path('purelib')]))
        subprocess.run([python,'-B','-X','utf8',*args],check=True,cwd=HTML,env=env)
    if part == 'vocal':
        prep = work/'voice'
        original = source.score/'project.json'
        if 'vocal_cleanup_v38' in source.project['accepted_vocal_project']:
            original = work/'performance_voice.json'
            original.write_text(json.dumps(source.project,ensure_ascii=False),encoding='utf8')
        # Some independent releases exported the draft footer from the
        # editable task. Restore only this flag in a private copy.
        pdf = pdfium.PdfDocument(str(source.paths['vocal_pdf']))
        try:
            first = pdf[0]
            text = first.get_textpage().get_text_range()
        finally:
            pdf.close()
        if '待校对自动草稿' in text.splitlines()[-1]:
            project = json.loads(original.read_bytes())
            if not project.get('automatic_draft'):
                original = work/'voice_input.json'
                original.write_text(json.dumps(dict(project,automatic_draft=True)),encoding='utf8')
        run(PROGRAM/'desktop/prepare_vocal_print.py','--source',original,'--output',prep)
        run('-c','import sys;from pathlib import Path;sys.path.insert(0,sys.argv[1]);'
            'from print_score import vocal_pdf;vocal_pdf(*map(Path,sys.argv[2:]))',
            PROGRAM/'desktop',original,dest,prep,printing=True)
    elif part == 'guitar':
        prep = source.prepared
        if not prep:
            prep = work/'prepared'
            run(HTML/'scripts/prepare_print_source.py','--source',source.score,'--output',prep)
        elif not (prep/'guitar/score.html').exists() and not (prep/'performance_voice.json').exists():
            prep = work/'prepared'
            (prep/'guitar').mkdir(parents=True)
            for name in ('project.json','guitar/repeat_plan.json'):
                (prep/name).write_bytes((source.prepared/name).read_bytes())
            (prep/'guitar/score.html').write_text('<!doctype html><title>只读排版数据</title>',encoding='utf8')
            sys.path.insert(0,str(HTML))
            if source.project.get('guitar_performance_edition'):
                from printing.performance_voice import original_layers
                (prep/'performance_voice.json').write_text(
                    json.dumps(original_layers(source.project,source.bars)),encoding='utf8')
            else:
                draw = runpy.run_path(str(HTML/'scripts/prepare_print_source.py'))['draw_saved_route']
                draw(source.project,source.plan,prep)
        breaks = source.score/'guitar/printed_system_breaks.json'
        run('-m','printing.engine','--source',prep,'--output',dest,
            *(['--layout-only','--system-breaks',breaks] if breaks.is_file() else []),printing=True)
    elif part == 'piano':
        from piano_v2_stage import pack
        from piano_v2_source import ROOT,AUDIT
        if source.mode in ('installed','rebuilt'):
            rows = json.loads((ROOT/AUDIT).read_bytes())['release']['songs']
            number, = (i for i,r in enumerate(rows,1) if r['song']==source.title)
            pack(work,[number])
            packet = work/f'{number:02}.json.gz'
        else:
            packet = source.prepared.parent/'piano.json.gz'
        env = dict(os.environ,PYTHONDONTWRITEBYTECODE='1',PYTHONUTF8='1',ONLY_SCORE='1',
                   PYTHONPATH=str(PROGRAM/'tools'))
        subprocess.run([sys.executable,'-B',HTML/'piano_printing/engrave.py',packet],
                       cwd=work,check=True,env=env)
        dest = work/'out'/packet.name.split('.')[0]
        run(HTML/'piano_printing/browser.py',dest,printing=True)
    else:
        raise ValueError(part)
    return dest

def export_part(source,part,folder,replay_dir,*,exact=False,registered=False):
    """Build one independent directory. Only verified parts get a final JSON."""
    from score_follow_schema import assemble
    from score_follow_verify import compare, verify, overlay
    folder.mkdir(parents=True,exist_ok=False)
    pdf = source.paths[part+'_pdf']
    replay_pdf, = replay_dir.glob('*.pdf')
    raw = json.loads((replay_dir/f'follow_{part}.json').read_bytes())
    pages = render(pdf,folder,source.files[part+'_pdf']['pages'])
    checks = compare(pdf,replay_pdf,part,raw)
    data = assemble(source,part,pages,raw)
    report = dict(pages=checks,part=part,song=source.title,visits=len(data['visits']),
                  systems=len(data['systems']),max_bytes=max((folder/p['image']).stat().st_size for p in pages),
                  registered=registered,exact_required=exact)
    (folder/'verification.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf8')
    overlay(data,folder,1,folder/'diagnostic.png')
    verify(source,data,folder,checks,exact=exact,registered=registered)
    (folder/f'follow_{part}.json').write_text(json.dumps(data,ensure_ascii=False,allow_nan=False,
                                                        separators=(',',':')),encoding='utf8')
    return report


def main():
    import argparse
    import tempfile
    from score_follow_sources import iter_sources
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--song',action='append',help='正式清单中的完整曲名，可重复')
    parser.add_argument('--part',choices=['guitar','piano','vocal'],action='append')
    parser.add_argument('--output',type=Path,required=True,help='新建输出目录')
    parser.add_argument('--exact',action='store_true',help='要求每页像素完全相同')
    parser.add_argument('--register',action='store_true',help='允许跨平台谱行纵向平移，仍限横向和校正后误差 < 0.5 mm')
    parser.add_argument('--font-dir',type=Path,help='Windows 隔离试跑的 NotoSansCJK 两份 TTC 所在目录')
    args = parser.parse_args()
    out = args.output.resolve()
    if any(out.is_relative_to((PROGRAM.parent/name).resolve()) for name in ('成品乐谱','钢琴工程归档','可编辑工程')):
        parser.error('输出目录不能在正式库或工程目录中')
    out.mkdir(parents=True,exist_ok=False)
    for source in iter_sources(songs=args.song):
        for part in args.part or ['guitar','piano','vocal']:
            with tempfile.TemporaryDirectory(dir=RUNTIME,prefix='follow-') as work:
                replay_dir = replay(source,part,Path(work),args.font_dir)
                result = export_part(source,part,out/source.song_id/part,replay_dir,
                                     exact=args.exact,registered=args.register)
                print(source.title,part,len(result['pages']),result['visits'],result['max_bytes'],flush=True)


if __name__=='__main__':
    main()
