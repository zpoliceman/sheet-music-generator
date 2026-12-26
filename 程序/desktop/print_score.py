"""导出吉他谱、人声简谱及同一份演奏工程对应的试听文件。"""
import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
HTML = ROOT / 'HTML'
sys.path.insert(0, str(HTML))
sys.path.insert(0, str(ROOT / 'tools'))
from platform_runtime import MODEL_PYTHON, CHROME
from workspace_location import is_score_source
from printing.engine import safe_title
from returned_catalogue import ROLE_SUFFIXES, PDF_ROLES, delivery_filename


def sha(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def read(path):
    return json.loads(path.read_text(encoding='utf-8-sig'))


def pdf_text(path, first_page=False):
    import pypdfium2 as pdfium
    parts = []
    with pdfium.PdfDocument(str(path)) as document:
        for i in range(1 if first_page else len(document)):
            page = document[i]
            try:
                text = page.get_textpage()
                try:
                    parts.append(text.get_text_bounded())
                finally:
                    text.close()
            finally:
                page.close()
    return ''.join(parts)


def command(args):
    result = subprocess.run([str(a) for a in args], cwd=HTML,
                            env={**os.environ, 'PYTHONIOENCODING': 'utf-8', 'PYTHONDONTWRITEBYTECODE': '1'},
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    if result.stdout:
        print(result.stdout, end='', flush=True)
    if result.returncode:
        detail = next((line.strip() for line in reversed(result.stdout.splitlines()) if line.strip()), '打印子程序没有返回具体说明。')
        raise ValueError('曲谱导出子程序停止：' + detail)


def vocal_pdf(source, output, prepared):
    from playwright.sync_api import sync_playwright
    from pypdf import PdfReader
    from PIL import Image, ImageStat
    import pypdfium2 as pdfium
    info = read(prepared / 'source.json')
    from measure_row_policy import require_three
    require_three(info['bars_per_row'])
    output.mkdir()
    title = safe_title(info['title'])
    pdf = output / (title + '_简谱.pdf')
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=CHROME, headless=True)
        try:
            page = browser.new_page(viewport={'width': 1000, 'height': 1400})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(Path(info['html']).as_uri(), wait_until='load')
            page.evaluate('document.fonts.ready')
            page.emulate_media(media='print')
            # 仅裁去SVG的空白边缘，完整包含文字、连线及音符。
            page.evaluate("""() => {
                for(const svg of document.querySelectorAll('.music-row svg')){
                    const box=svg.getBBox(), old=svg.viewBox.baseVal;
                    const top=Math.min(0,box.y-5);
                    // Keep the horizontal ruler used to fit the notation and measure type.
                    svg.setAttribute('viewBox',[old.x,top,old.width,Math.max(90,box.y+box.height+7-top)].join(' '));
                    svg.style.overflow='visible';
                    svg.removeAttribute('height');
                }
            }""")
            bounds = page.evaluate("""(caption) => {
                const rows=[...document.querySelectorAll('.music-row')],sheets=[];
                function create(){
                    const sheet=document.createElement('article');sheet.className='sheet';
                    const header=document.createElement('header');header.innerHTML=document.querySelector(sheets.length?'#continued-header':'#first-header').innerHTML;
                    const main=document.createElement('main'),footer=document.createElement('footer');footer.textContent=caption+(sheets.length+1);
                    sheet.append(header,main,footer);document.body.append(sheet);sheets.push(sheet);return sheet;
                }
                let sheet=create();
                for(const row of rows){
                    let main=sheet.querySelector('main');main.append(row);
                    if(row.getBoundingClientRect().bottom>sheet.querySelector('footer').getBoundingClientRect().top-6 && main.children.length>1){
                        row.remove();sheet=create();main=sheet.querySelector('main');main.append(row);
                    }
                }
                document.querySelector('#vocal-rows').remove();
                sheets.forEach((s,i)=>s.querySelector('footer').textContent=caption+(i+1)+' / '+sheets.length);
                return sheets.map(s=>{const rows=[...s.querySelectorAll('.music-row')],f=s.querySelector('footer').getBoundingClientRect();
                    return {rows:rows.length,bottom:rows.at(-1).getBoundingClientRect().bottom,footer:f.top,overflow:s.scrollWidth-s.clientWidth};});
            }""",info.get('draft_caption',''))
            type_errors=page.evaluate('''expected=>[...document.querySelectorAll('.sheet .music-row svg')].flatMap((svg,i)=>{
                const sheet=svg.closest('.sheet').getBoundingClientRect();
                const ink=svg.getBBox(), m=svg.getScreenCTM();
                const left=ink.x*m.a+m.e,right=(ink.x+ink.width)*m.a+m.e;
                if(left<sheet.left+1 || right>sheet.right-1)return [i+1];
                return [...svg.querySelectorAll('text[y="171"]')].some(t=>
                    Math.abs(parseFloat(getComputedStyle(t).fontSize)*t.getScreenCTM().d*.75-expected[i])>.025)?[i+1]:[];
            })''',info['lyric_point_sizes_by_system'])
            if type_errors:raise ValueError(f'人声简谱的实印字号或纸边净空不符，谱行 {type_errors}')
            counts=page.locator('.sheet .music-row svg').evaluate_all(
                '''rows => rows.map(r => r.querySelectorAll('[data-barline="vocal"]').length-1)''')
            require_three(counts)
            if counts!=info['bars_per_row']:raise ValueError('人声谱实印谱行的小节数量与排版结果不符')
            rendered_html=page.content()
            (output/'简谱_打印预览.html').write_text(rendered_html,encoding='utf-8')
            if errors or any(row['bottom'] > row['footer'] + .5 or row['overflow'] > 1 for row in bounds):
                raise ValueError('简谱版面超出纸张：' + str(bounds))
            from score_follow_capture import capture
            capture(page, output, 'vocal')
            page.pdf(path=str(pdf), prefer_css_page_size=True, print_background=True, tagged=True)
        finally:
            browser.close()
    reader = PdfReader(str(pdf))
    if len(reader.pages) != len(bounds):
        raise ValueError('简谱打印页数不符。')
    if sys.platform.startswith('linux'):
        from check_staff_pdf import vocal_paper_rows
        physical = [r['bars'] for r in vocal_paper_rows(pdf)]
        require_three(physical)
        if physical != info['bars_per_row']:
            raise ValueError('人声 PDF 实印小节数与排版计划不符。')
    text = pdf_text(pdf)
    actual = Counter(c for c in text if '\u4e00' <= c <= '\u9fff')
    missing = {c: n - actual[c] for c, n in info['chinese_glyphs'].items() if actual[c] < n}
    if missing:
        raise ValueError('简谱PDF丢失文字：' + str(missing))
    images = output / 'JPG'
    images.mkdir()
    document = pdfium.PdfDocument(str(pdf))
    paths = []
    try:
        for i in range(len(document)):
            page = document[i]
            bitmap = page.render(scale=300 / 72)
            try:
                path = images / (title + '_简谱_' + str(i + 1).zfill(2) + '.jpg')
                bitmap.to_pil().convert('RGB').save(path, format='JPEG', quality=95, optimize=True, dpi=(300, 300))
            finally:
                bitmap.close()
                page.close()
            with Image.open(path) as image:
                if image.width < 2400 or image.height < 3400 or ImageStat.Stat(image.convert('L')).stddev[0] < 5:
                    raise ValueError('JPG页为空白或分辨率不符。')
            paths.append(path)
    finally:
        document.close()
    archive = output / (title + '_简谱_JPG.zip')
    with zipfile.ZipFile(archive, 'w', compression=zipfile.ZIP_STORED) as z:
        for path in paths:
            z.write(path, path.name)
    with zipfile.ZipFile(archive) as z:
        if z.testzip() is not None or any(hashlib.sha256(z.read(path.name)).hexdigest() != sha(path) for path in paths):
            raise ValueError('简谱JPG压缩包校验失败。')
    if sha(source) != info['source_sha256']:
        raise ValueError('打印期间源工程发生变化。')
    return {'passed': True, 'pages': len(paths), 'rows': info['rows'], 'all_lyrics_present': True, 'browser_layout': bounds}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, required=True)
    parser.add_argument('--full-recording', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--layout-only', action='store_true', help='沿用已确认的演奏，检查完整乐句的印刷反复')
    parser.add_argument('--saved-layout', type=Path)
    audio_mode = parser.add_mutually_exclusive_group()
    audio_mode.add_argument('--skip-audio', action='store_true', help='仅导出 JPG 时无需生成试听文件。')
    audio_mode.add_argument('--skip-originals', action='store_true', help='用于没有原声音轨的合成工程测试。')
    args = parser.parse_args()
    source = args.source.resolve()
    output = args.output.resolve()
    if not is_score_source(source, ROOT) or not source.is_file() or not output.is_relative_to(HTML / 'runtime'):
        raise ValueError('打印输入或工作目录无效。')
    original_sha = sha(source)
    output.mkdir(parents=True, exist_ok=False)
    original = source.parent
    prepared = output.parent / 'prepared_guitar'
    # 新、旧工程统一通过只读适配，确保印刷需要的时间列和反复语义齐全。
    command([MODEL_PYTHON, '-B', '-X', 'utf8', HTML / 'scripts/prepare_print_source.py', '--source', original, '--output', prepared, *(['--saved-layout', args.saved_layout] if args.saved_layout else []), *(['--layout-only'] if args.layout_only else [])])
    system_breaks = original / 'guitar/printed_system_breaks.json'
    command([sys.executable, '-B', '-X', 'utf8', '-m', 'printing.engine', '--source', prepared, '--output', output / '吉他伴奏谱', *(['--system-breaks', system_breaks] if args.layout_only and system_breaks.is_file() else []), *(['--layout-only'] if args.layout_only else [])])
    guitar = read(output / '吉他伴奏谱/verification.json')
    sys.path.insert(0,str(ROOT/'tools'))
    from measure_row_policy import require_three
    require_three(guitar['bars_per_row'])
    if not guitar['passed']:
        raise ValueError('吉他打印校验没有通过。')
    if sys.platform.startswith('linux'):
        from check_staff_pdf import measure
        row_widths = [r['chart_grid_width_mm'] for r in guitar['layout_rows']] if 'layout_rows' in guitar else None
        geometry=measure(next((output/'吉他伴奏谱').glob('*.pdf')), expected_charts=guitar['inline_diagrams'],
                         row_widths_mm=row_widths)
        actual_counts=[row['bars'] for row in geometry['rows']]
        require_three(actual_counts)
        if not geometry['passed'] or actual_counts!=guitar['bars_per_row']:
            raise ValueError(f"吉他 PDF 的谱行或指型图未通过实印检查。端点偏差 {geometry['points']}，"
                             f"指型图 {geometry['charts_measured']}/{guitar['inline_diagrams']}，"
                             f"宽高缩放比例最大偏差 {geometry['max_chart_aspect_error']:.4f}，"
                             f"指板宽度最大偏差 {geometry['max_chart_width_error_mm']:.3f} 毫米")
        (output/'吉他伴奏谱/实印边界.json').write_text(json.dumps(geometry,ensure_ascii=False,indent=1),'utf8')
    vocal_source = output.parent / 'prepared_vocal'
    sys.path.insert(0, str(ROOT / 'tools'))
    from tempo_display import reference_tempo_caption
    performance_source = Path(guitar['performance_project']).resolve(strict=True)
    if performance_source.name != 'project.json' or not performance_source.is_relative_to(output.parent):
        raise ValueError('吉他打印没有返回本次实际采用的演奏工程。')
    performance_sha = sha(performance_source)
    performance_plan = performance_source.parent/'guitar/repeat_plan.json'
    performance_plan_sha = sha(performance_plan)
    voice = read(performance_source)['accepted_vocal_project']
    vocal_input = performance_source if 'vocal_cleanup_v38' in voice else source
    command([MODEL_PYTHON, '-B', '-X', 'utf8', ROOT / 'desktop/prepare_vocal_print.py', '--source', vocal_input, '--output', vocal_source])
    vocal = vocal_pdf(vocal_input, output / '简谱', vocal_source)
    caption = reference_tempo_caption(voice)
    tempo_checks = {}
    roles = {}
    for kind, role in zip(('吉他伴奏谱', '简谱'), PDF_ROLES):
        pdfs = list((output / kind).glob('*.pdf'))
        if len(pdfs) != 1:
            raise ValueError('参考速度检查需要唯一的PDF：' + kind)
        text = pdf_text(pdfs[0], first_page=True)
        if ''.join(caption.split()) not in ''.join(text.split()):
            raise ValueError(kind + '的参考速度标注与最终工程不一致。')
        tempo_checks[kind] = {'passed': True, 'caption': caption}
        roles[pdfs[0]] = role

    if not args.skip_audio:
        label = safe_title(read(vocal_source / 'source.json')['title'])
        command([MODEL_PYTHON, '-B', '-X', 'utf8', ROOT / 'tools/score_audio_delivery.py',
                 '--project', performance_source, '--output', output, '--label', label,
                 '--source-root', original, *(['--full-recording'] if args.full_recording else []),
                 *(['--skip-originals'] if args.skip_originals else [])])
        for role in ROLE_SUFFIXES:
            if role in PDF_ROLES or (args.skip_originals and role not in ('guitar_midi', 'guitar_audio')):
                continue
            path = output / delivery_filename(label, role)
            if not path.is_file():
                raise ValueError('未生成试听文件：' + path.name)
            roles[path] = role

    if (sha(source) != original_sha or sha(performance_source) != performance_sha
            or sha(performance_plan) != performance_plan_sha):
        raise ValueError('导出期间源工程或实印反复路线发生变化。')
    kinds = {'.pdf': 'pdf', '.mid': 'midi', '.mp3': 'audio', '.jpg': 'jpg', '.zip': 'jpg'}
    files = []
    for path in sorted(output.rglob('*')):
        if path not in roles and not (path.suffix.lower() in ('.jpg', '.zip') and path.is_file()):
            continue
        item = {'path': path.relative_to(output).as_posix(), 'sha256': sha(path), 'kind': kinds[path.suffix.lower()]}
        if path in roles:
            item['role'] = roles[path]
        files.append(item)
    report = {'passed': True, 'source': str(source), 'source_sha256': original_sha, 'guitar': {'pages': guitar['pages'], 'layout': guitar['layout_id']}, 'vocal': vocal, 'reference_tempo': tempo_checks, 'files': files}
    if args.full_recording:
        report['full_recording'] = True
    (output / 'desktop_export.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    print(json.dumps({'passed': True, 'guitar_pages': guitar['pages'], 'vocal_pages': vocal['pages']}, ensure_ascii=False))


if __name__ == '__main__':
    main()
