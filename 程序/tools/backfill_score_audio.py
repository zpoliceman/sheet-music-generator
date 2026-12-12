"""用已核对的打印工程为本机正式双 PDF 补齐 MIDI 和四轨试听。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import os
import subprocess
from tempfile import TemporaryDirectory
import sys

from regression_songs import SONGS
from printed_guitar_baseline import extract
from publish_local_right_hand import catalogue_lock, digest, replace_files
from score_audio_delivery import (
    SongClock, audio_frames, deliver, delivery_parts, synthesize_guitar_samples,
    validate_delivery_midi, validate_mp3,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'desktop'))
from returned_catalogue import AUDIO_ROLES, PDF_ROLES, render_library, validate_snapshot

MANIFEST = '全部乐谱.download.json'


def load(path):
    return json.loads(path.read_bytes())


def protected(root, pdfs):
    paths = set(pdfs) | set((root / '可编辑工程').rglob('project.json'))
    return {path: digest(path) for path in paths}


def catalogue_pdfs(returned, previous):
    songs, pages = {}, {}
    for item in previous['files']:
        if not item['path'].endswith('.pdf'):
            continue
        parent, song, name = item['path'].split('/')
        role = 'vocal_pdf' if name.endswith('_人声简谱.pdf') else 'guitar_pdf'
        path = returned / item['path']
        if (parent != '乐谱' or path.resolve() != path or name != f'{song}_' +
                ('人声简谱.pdf' if role == 'vocal_pdf' else '吉他弹唱谱.pdf')):
            raise ValueError(f'正式 PDF 路径不符合固定命名：{path}')
        if path.with_suffix('.本机选法.json').exists():
            raise ValueError(f'{song} 使用本机选法，请提供对应的实印工程和服务器摘要再补齐')
        if role in songs.setdefault(song, {}) or digest(path) != item['sha256']:
            raise ValueError(f'正式 PDF 与已安装清单不符：{path}')
        songs[song][role] = path
        pages[item['sha256']] = item['pages']
    if len(songs) != previous['songs'] or any(set(roles) != set(PDF_ROLES) for roles in songs.values()):
        raise ValueError('现有清单缺少正式 PDF，请先完成接收')
    return songs, pages


def print_record(directory, pdf, source):
    identity = load(directory / '身份.json')
    if identity['source'] != digest(source) or identity['pdf'] != digest(pdf):
        raise ValueError(f'打印工程与正式 PDF 或源工程摘要不符：{pdf}')
    packet = directory / 'prepared/project.json'
    plan_path = packet.parent / 'guitar/repeat_plan.json'
    baseline_path = directory / '演奏基准.json'
    baseline = load(baseline_path) if baseline_path.is_file() else extract(directory, pdf)
    if (baseline['default_pdf_sha256'], baseline['prepared_sha256'], baseline['route_sha256']) != (
            identity['pdf'], digest(packet), digest(plan_path)):
        raise ValueError(f'实印演奏记录的摘要不符：{pdf}')
    return packet, load(plan_path), baseline


def rebuild_print(source, pdf, pages, directory, html):
    """只有逐页像素完全相同时，重建的工程才可用于既有正式谱。"""
    import hashlib
    import pypdfium2 as pdfium

    def pixels(path):
        result = []
        with pdfium.PdfDocument(path) as document:
            for index in range(len(document)):
                page = document[index]
                try:
                    bitmap = page.render(scale=120/72)
                    try:
                        result.append((bitmap.width, bitmap.height, hashlib.sha256(bitmap.buffer).digest()))
                    finally:
                        bitmap.close()
                finally:
                    page.close()
        return result

    directory.mkdir()
    prepared, printed = directory/'prepared', directory/'printed'
    env = {**os.environ, 'PYTHONIOENCODING':'utf-8', 'PYTHONDONTWRITEBYTECODE':'1'}
    args = [sys.executable, '-B', '-m', 'printing.engine', '--source', prepared,
            '--output', printed, '--layout-only']
    system_breaks = source.parent/'guitar/printed_system_breaks.json'
    if system_breaks.is_file():
        args += ['--system-breaks', system_breaks]
    subprocess.run([sys.executable, '-B', 'scripts/prepare_print_source.py', '--source', source.parent,
                    '--output', prepared, '--layout-only'], cwd=html, env=env, check=True)
    subprocess.run(args, cwd=html, env=env, check=True)
    report = load(printed/'verification.json')
    if not report['passed'] or report['pages'] != pages or pixels(pdf) != pixels(printed/report['output_pdf']):
        raise ValueError(f'重印与当前正式 PDF 的逐页像素不符：{pdf}')
    (directory/'身份.json').write_text(json.dumps({
        'song': pdf.parent.name, 'source': digest(source), 'pdf': digest(pdf), 'pages': pages,
    }, ensure_ascii=False), encoding='utf-8')
    return directory


def checked_performance(packet, plan, baseline):
    project = load(packet)
    track, voice, bars = delivery_parts(project, print_plan=plan)
    required = sorted((b['start'] + n['at'], b['start'] + n['at'] + n['length'], n['string'], n['fret'])
                      for b in baseline['measures'] for n in b['notes'])
    observed = sorted((n['start_tick'], n['end_tick'], n['string'], n['fret']) for n in track['notes'])
    if observed != required or len(bars) != len(baseline['measures']):
        raise ValueError(f'导出音符与实印逐弦起止拍位不一致：{packet}')
    return project, track, voice, bars


def backfill(root, rebuilt=(), *, workers=2, verify_only=False):
    root = root.resolve()
    returned = root / '成品乐谱/服务器回传'
    manifest = returned / MANIFEST
    previous_bytes = manifest.read_bytes()
    previous = json.loads(previous_bytes)
    songs, pages = catalogue_pdfs(returned, previous)
    pdfs = [pdf for files in songs.values() for pdf in files.values()]
    before = protected(root, pdfs)
    registry = root / '程序/HTML/runtime/default_right_hand_sources'
    packets = {}
    for record in registry.glob('*/身份.json'):
        binding = load(record)
        if binding['song'] in songs and binding['pdf'] == digest(songs[binding['song']]['guitar_pdf']):
            packets[binding['song']] = record.parent
    for directory in rebuilt:
        identity = load(directory / '身份.json')
        packets[identity['song']] = directory
    sources = {path.parents[2].name: path for path in (root / '可编辑工程').glob('*/*/score/project.json')}
    if verify_only:
        validate_snapshot(previous)
        existing = {}
        for item in previous['files']:
            path = returned/item['path']
            if digest(path) != item['sha256']:
                raise ValueError(f'安装后的摘要不符：{path}')
            if item['role'] not in PDF_ROLES:
                existing.setdefault(item['song'], {})[item['role']] = path
    html = root/'程序/HTML'
    with (
        TemporaryDirectory(prefix='.补齐试听-', dir=returned) as temp,
        TemporaryDirectory(prefix='.核对实印-', dir=html/'runtime') as rebuilt_temp
    ):
        stage = Path(temp)

        def build(song):
            pdf = songs[song]['guitar_pdf']
            directory = packets.get(song)
            if directory is None:
                directory = rebuild_print(sources[song], pdf, pages[digest(pdf)], Path(rebuilt_temp)/song, html)
            packet, plan, baseline = print_record(directory, pdf, sources[song])
            project, track, voice, bars = checked_performance(packet, plan, baseline)
            paths = existing[song] if verify_only else deliver(
                packet, stage / song, song, source_root=sources[song].parent)
            midi = validate_delivery_midi(paths['guitar_midi'], track, voice, bars)
            clock = SongClock(voice)
            frames = audio_frames(clock)
            for role in AUDIO_ROLES:
                validate_mp3(paths[role], frames)
            lead = clock.seconds(0) - clock.audio_origin_seconds
            if abs(frames / 44100 - (midi['duration_seconds'] + lead + .5)) > .002:
                raise ValueError(f'统一时钟与 MIDI 播放时长不匹配：{song}')
            verification = load(directory/'printed/verification.json')
            report = dict(song=song, played_bars=len(bars), printed_bars=verification['printed_measures'],
                          **midi, audio_frames=frames, audio_seconds=frames / 44100, lead_seconds=lead)
            if song == SONGS.get('eb_chorus'):
                guitar = project['arrangements']['guitar']
                rests = guitar.get('instrumental_arrangement_v2', {}).get('rest_intervals',
                                                                           guitar.get('rest_intervals', ()))
                samples = synthesize_guitar_samples(track['notes'], clock, frames, rests)
                report['opening_peak_before_mp3'] = float(abs(samples[:round(13.05 * 44100)]).max())
                report['opening_accents'] = [
                    {**{k: n[k] for k in ('string', 'fret', 'velocity')},
                     'seconds': clock.seconds(n['start_tick']) - clock.audio_origin_seconds}
                    for n in track['notes'] if n.get('melody_accent')
                    and 13.05 <= clock.seconds(n['start_tick']) - clock.audio_origin_seconds <= 16]
                if report['opening_peak_before_mp3'] or not any(
                    n['string'] == 3 and n['fret'] == 0 and abs(n['seconds'] - 14.84) < .01
                    for n in report['opening_accents']
                ):
                    raise ValueError(f'{song} 的前奏休止或 14.84 秒三弦空弦重音不符')
            print(json.dumps(report, ensure_ascii=False), flush=True)
            return song, paths

        with ThreadPoolExecutor(workers) as executor:
            attachments = dict(executor.map(build, songs))
        if verify_only:
            if before != protected(root, pdfs) or manifest.read_bytes() != previous_bytes:
                raise ValueError('核验期间正式成品或源工程换版')
            print(f'离线读回核验通过，{len(songs)} 首、{len(previous["files"])} 件。')
            return
        entries = {song: {**paths, **attachments[song]} for song, paths in songs.items()}
        relative = {p: f'乐谱/{song}/{p.name}' for song, paths in attachments.items() for p in paths.values()}
        indexes = render_library(returned / '乐谱', entries, row_source=previous['html'], cached_pages=pages,
                                 relative_paths=relative, history_source=(returned/'查阅.html').read_text('utf-8-sig'))
        validate_snapshot(indexes)
        files = {returned / path: staged for staged, path in relative.items()}
        files.update({
            returned / '查阅.html': indexes['history_html'].encode(),
            returned / '全部乐谱.html': indexes['library_html'].encode(),
            root / '全部乐谱.html': indexes['html'].encode(),
            manifest: json.dumps(indexes, ensure_ascii=False, indent=2).encode() + b'\n',
        })
        with catalogue_lock(returned):
            if before != protected(root, pdfs) or manifest.read_bytes() != previous_bytes:
                raise ValueError('补齐期间正式成品或源工程换版，已停止安装')
            replace_files(files)
            for item in indexes['files']:
                if digest(returned / item['path']) != item['sha256']:
                    raise ValueError(f'安装后校验失败：{item["path"]}')
            if before != protected(root, pdfs):
                raise ValueError('安装后正式 PDF 或源工程有变化')
    print(f'已校验 {len(songs)} 首、{len(indexes["files"])} 件正式成品，{len(pdfs)} 份 PDF 和 '
          f'{len(before) - len(pdfs)} 份源工程的 SHA-256 均与安装前一致。')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--workspace', type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument('--verified-print', type=Path, action='append', default=[],
                        help='补充已有逐页核对记录的打印目录，目录中应有身份.json、prepared 和 printed')
    parser.add_argument('--workers', type=int, default=2)
    parser.add_argument('--verify-only', action='store_true', help='从已安装 v2 清单逐曲读回，保持所有正式成品')
    args = parser.parse_args()
    backfill(args.workspace, args.verified_print, workers=args.workers, verify_only=args.verify_only)
