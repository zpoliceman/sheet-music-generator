"""生成包含七种成品角色的正式回传清单和离线查谱页面。"""
import hashlib
from html import escape, unescape
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
from urllib.parse import quote, unquote

ROLE_SUFFIXES = {
    'guitar_pdf': '吉他弹唱谱.pdf',
    'vocal_pdf': '人声简谱.pdf',
    'guitar_midi': '吉他弹唱谱.mid',
    'guitar_audio': '吉他弹唱谱.mp3',
    'accompaniment_audio': '原曲伴奏.mp3',
    'mix_audio': '原唱.mp3',
    'vocals_audio': '单人声.mp3',
}
PDF_ROLES = ('guitar_pdf', 'vocal_pdf')
GUITAR_ROLES = ('guitar_pdf', 'guitar_midi', 'guitar_audio')
AUDIO_ROLES = ('guitar_audio', 'accompaniment_audio', 'mix_audio', 'vocals_audio')
AUDIO_ATTRS = ('guitar', 'acc', 'mix', 'vocals')
RETURN_PREFIX = '成品乐谱/服务器回传/'
HOST_PREFIX = RETURN_PREFIX + '乐谱/'
VERSION = re.compile(r'(?P<stamp>\d{4}-\d\d-\d\d \d\d-\d\d-\d\d) (?P<song>.+) [a-f0-9]{20}')
ROW = re.compile(r'<tr\b[^>]*\bdata-search=[^>]*>.*?</tr>', re.S)
BODY = re.compile(r'(<tbody>).*?(</tbody>)', re.S)
SNAPSHOT = '全部乐谱.json'


def delivery_label(song):
    return re.sub(r'[^\w .（）()-]', '_', song).strip(' .')[:80].rstrip(' .') or '乐谱'


def delivery_filename(label, role):
    return f'{label}_{ROLE_SUFFIXES[role]}'


def catalogue_rows(markup):
    rows = {}
    for match in ROW.finditer(markup):
        row = match[0]
        key = re.search(r'\bdata-score-key="([^"]+)"', row.split('>', 1)[0])
        if key:
            song = unescape(key[1])
        else:
            link = re.search(r'href="([^"]+)"', row)
            if not link:
                raise ValueError('曲目缺少 PDF 链接')
            path = unquote(unescape(link[1]))
            if path.startswith(HOST_PREFIX) or path.startswith('乐谱/'):
                label = path.removeprefix(HOST_PREFIX).removeprefix('乐谱/').split('/')[0]
                version = VERSION.fullmatch(label)
                song = version['song'] if version else label
            else:
                parts = path.split('/')
                if len(parts) < 3 or parts[0] != '成品乐谱':
                    raise ValueError('查谱入口未指向成品目录')
                song = parts[1]
        if song in rows:
            raise ValueError('曲目重复：' + song)
        rows[song] = row[:row.index('</td>') + len('</td>')]
    return rows


def new_row(song):
    artist, sep, title = song.partition(' - ')
    if not sep:
        artist, title = '', song
    return (f'<tr data-search="{escape(song.lower(), quote=True)}">'
            f'<td><span class="song">{escape(title)}</span>'
            f'<span class="artist">{escape(artist)}</span></td>')


def role_pdf(folder, song, role):
    role = {'吉他伴奏谱': 'guitar_pdf', '吉他弹唱谱': 'guitar_pdf',
            '人声简谱': 'vocal_pdf'}.get(role, role)
    if role not in PDF_ROLES:
        raise ValueError('未知 PDF 角色：' + role)
    preferred = folder / delivery_filename(delivery_label(song), role)
    names = [ROLE_SUFFIXES[role]]
    if role == 'guitar_pdf':
        names.append('吉他伴奏谱.pdf')
    for name in names:
        for path in (folder / f'{delivery_label(song)}_{name}', folder / name):
            if path.is_file():
                return path
        candidates = sorted(folder.glob(f'*_{name}'))
        if len(candidates) > 1:
            raise ValueError(f'{song} 的 {name} 有多份，无法确定正式成品')
        if candidates:
            return candidates[0]
    return preferred


def file_digest(path):
    with path.open('rb') as handle:
        return hashlib.file_digest(handle, 'sha256').hexdigest()


def pdf_pages(path):
    try:
        import pypdfium2
    except ImportError:
        info = subprocess.check_output(['pdfinfo', str(path)], env={**os.environ, 'LC_ALL': 'C'})
        match = re.search(rb'(?m)^Pages:\s+(\d+)', info)
        if not match:
            raise ValueError('无法读取 PDF 页数：' + str(path))
        return int(match[1])
    with pypdfium2.PdfDocument(str(path)) as document:
        return len(document)


def valid_role_path(song, role, path):
    parts = path.split('/')
    if len(parts) != 3 or parts[0] != '乐谱':
        return False
    folder, filename = parts[1:]
    if any(not re.fullmatch(r'[\w .（）()-]+', part) or part != part.strip(' .')
           for part in (folder, filename)):
        return False
    version = VERSION.fullmatch(folder)
    if folder != song and (not version or version['song'] != song):
        return False
    suffixes = [ROLE_SUFFIXES[role]]
    if role == 'guitar_pdf':
        suffixes.append('吉他伴奏谱.pdf')
    if role in PDF_ROLES:
        return any(filename == suffix or filename.endswith('_' + suffix) for suffix in suffixes)
    return filename == delivery_filename(delivery_label(song), role)


def validate_snapshot(snapshot):
    files = snapshot['files']
    if snapshot.get('version') != 2 or type(snapshot.get('songs')) is not int or snapshot['songs'] < 1:
        raise ValueError('需要新版七件套清单')
    by_song, paths = {}, set()
    for item in files:
        role, song, path = item['role'], item['song'], item['path']
        if (role not in ROLE_SUFFIXES or not song or path.casefold() in paths
                or not valid_role_path(song, role, path)
                or not re.fullmatch(r'[a-f0-9]{64}', item['sha256'])):
            raise ValueError('无效回传项：' + path)
        pages = item.get('pages')
        if role in PDF_ROLES and (type(pages) is not int or pages < 1):
            raise ValueError('无效的 PDF 页数：' + path)
        if role not in PDF_ROLES and 'pages' in item:
            raise ValueError('试听文件不应登记纸面页数：' + path)
        roles = by_song.setdefault(song, {})
        if role in roles:
            raise ValueError(f'{song} 重复登记 {role}')
        paths.add(path.casefold())
        roles[role] = PurePosixPath(path).parent
    if len(by_song) != snapshot['songs']:
        raise ValueError('回传清单曲目数与登记不符')
    for song, roles in by_song.items():
        if roles.keys() != ROLE_SUFFIXES.keys() or len(set(roles.values())) != 1:
            raise ValueError(f'{song} 的七件成品不完整或目录不一致')


def render_relative_catalogue(markup):
    """首页可在仓库根目录打开，也可随回传文件夹单独复制。"""
    return (markup.replace(quote(RETURN_PREFIX), '')
            .replace(RETURN_PREFIX, '')
            .replace('href="maintained/', 'href="../../maintained/'))


def history_document(files, *, history_source='', archive_library=None):
    songs = {}
    for record in files:
        songs.setdefault(record['song'], {})[record['role']] = record
    rows = []
    for song, records in songs.items():
        links = []
        for role, text in zip((*PDF_ROLES, 'guitar_midi'), ('吉他弹唱谱', '人声简谱', 'MIDI')):
            path = quote(records[role]['path'])
            extra = ' download' if role == 'guitar_midi' else ''
            links.append(f'<a href="{path}"{extra}>{text}</a>')
        rows.append(f'<tr><td>{escape(song)}</td><td>' + '　'.join(links) + '</td></tr>')
    saved = re.search(r'<h2>历史版本</h2>\s*<table>.*?</table>', history_source, re.S)
    archive = saved[0] if saved else ''
    if archive_library is not None:
        active = {PurePosixPath(record['path']).parts[1] for record in files}
        historical = []
        for folder in sorted(archive_library.iterdir(), reverse=True):
            version = VERSION.fullmatch(folder.name)
            if not folder.is_dir() or not version or folder.name in active:
                continue
            song = version['song']
            paths = [role_pdf(folder, song, role) for role in PDF_ROLES]
            if not all(path.is_file() for path in paths):
                continue
            links = [f'<a href="{quote("乐谱/" + file.relative_to(archive_library).as_posix())}">{text}</a>'
                     for file, text in zip(paths, ('吉他弹唱谱', '人声简谱'))]
            historical.append(f'<tr><td>{escape(folder.name)}</td><td>' + '　'.join(links) + '</td></tr>')
        if historical:
            archive = '<h2>历史版本</h2><table>' + ''.join(historical) + '</table>'
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>服务器回传的乐谱</title><style>body{font:16px/1.65 system-ui,sans-serif;color:#172b2b;'
            'max-width:900px;margin:3em auto;padding:0 1em}td{padding:.75em .35em;border-bottom:1px solid #ddd}'
            'a{color:#145b53}table{width:100%}</style><h1>服务器回传的乐谱</h1>'
            '<p><a href="全部乐谱.html">打开试听页面</a></p><h2>当前版</h2><table>'
            + ''.join(rows) + '</table>' + archive + '</html>')


def html_row(song, first_cell, records, prefix):
    first_cell = re.sub(r' data-score-key="[^"]*"', '', first_cell, count=1)
    first_cell = first_cell.replace('<tr ', f'<tr data-score-key="{escape(song, quote=True)}" ', 1)
    urls = {role: quote(prefix + item['path'].removeprefix('乐谱/'))
            for role, item in records.items()}
    links = []
    for role, part, label in zip(PDF_ROLES, ('guitar', 'vocal'), ('吉他谱', '简谱')):
        caption = escape(f"打开{song}的{label}，共{records[role]['pages']}页", quote=True)
        links.append(f'<td><a data-part="{part}" href="{urls[role]}" aria-label="{caption}" '
                     f'target="_blank" rel="noopener">{label}</a></td>')
    tracks = ' '.join(f'data-{attr}-audio="{urls[role]}"' for attr, role in zip(AUDIO_ATTRS, AUDIO_ROLES))
    midi = urls['guitar_midi']
    links.append(f'<td class="audition-cell"><button type="button" {tracks} data-midi="{midi}">'
                 f'▶ 试听</button> <a href="{midi}" download>MIDI</a></td>')
    return first_cell + ''.join(links) + '</tr>'


def render_library(library, entries, *, row_source='', cached_pages=None, reported=None,
                   href_prefix=HOST_PREFIX, relative_paths=None, history_source='', archive_library=None):
    """使用确定的正式文件和页数渲染清单。暂存文件可指明其提交后的相对路径。"""
    library = Path(library)
    row_order = catalogue_rows(row_source) if isinstance(row_source, str) else dict(row_source)
    row_order.update({song: new_row(song) for song in entries if song not in row_order})
    rows, files = [], []
    for song, first_cell in row_order.items():
        if song not in entries:
            continue
        roles = entries[song]
        if roles.keys() != ROLE_SUFFIXES.keys():
            raise ValueError(f'{song} 的七种正式成品角色不齐全')
        records = {}
        for role in ROLE_SUFFIXES:
            path = Path(roles[role])
            if not path.is_file():
                raise FileNotFoundError(f'{song} 缺少正式文件 {role}：{path}')
            rel = (relative_paths or {}).get(path)
            if rel is None:
                rel = '乐谱/' + path.relative_to(library).as_posix()
            checksum = file_digest(path)
            item = dict(song=song, role=role, path=rel, sha256=checksum)
            if role in PDF_ROLES:
                item['pages'] = ((reported or {}).get(path) or (cached_pages or {}).get(checksum)
                                 or pdf_pages(path))
            records[role] = item
        files.extend(records.values())
        rows.append(html_row(song, first_cell, records, href_prefix))
    if not rows:
        raise ValueError('尚无完整的成品可供查阅')
    template = Path(__file__).with_name('returned_catalogue.html').read_text('utf-8')
    markup = BODY.sub(lambda m: m[1] + '\n' + '\n'.join(rows) + '\n' + m[2], template, count=1)
    markup = markup.replace('id="count" role="status">共 0 首', f'id="count" role="status">共 {len(rows)} 首')
    history = history_document(files, history_source=history_source, archive_library=archive_library)
    snapshot = dict(version=2, songs=len(rows), files=files, html=markup,
                    library_html=render_relative_catalogue(markup), history_html=history,
                    history_sha256=hashlib.sha256(history.encode('utf-8')).hexdigest())
    validate_snapshot(snapshot)
    return snapshot


def render_snapshot(workspace, current_song=None, reported=None, *, staged=None):
    workspace = Path(workspace)
    root = workspace / '主机回传'
    library = root / '乐谱'
    previous = root / SNAPSHOT
    native = workspace / '全部乐谱.html'
    prior = json.loads(previous.read_bytes()) if previous.is_file() else {}
    current_rows = catalogue_rows(native.read_text('utf-8-sig')) if native.is_file() else {}
    prior_rows = catalogue_rows(prior['html']) if prior else {}
    rows = {**prior_rows, **current_rows}
    latest = {}
    for folder in library.iterdir():
        if not folder.is_dir():
            continue
        if folder.name in rows:
            latest[folder.name] = (('9999', 0, folder.name), folder)
        elif (version := VERSION.fullmatch(folder.name)) and version['song'] in rows:
            order = (version['stamp'], folder.stat().st_mtime_ns, folder.name)
            song = version['song']
            if song not in latest or order > latest[song][0]:
                latest[song] = (order, folder)
    if current_song and not staged:
        latest[current_song] = (('9999', 0, current_song), library / current_song)
    if prior_rows.keys() - latest.keys() - ({current_song} if staged else set()):
        raise ValueError('缺少上次已回传的曲目，保留原索引')
    entries = {}
    for song, (_, folder) in latest.items():
        if song == current_song and staged:
            continue
        entries[song] = {
            role: (role_pdf(folder, song, role) if role in PDF_ROLES
                   else folder / delivery_filename(delivery_label(song), role))
            for role in ROLE_SUFFIXES
        }
    relative_paths = {}
    if staged:
        entries[current_song] = staged
        relative_paths = {path: f'乐谱/{current_song}/{delivery_filename(current_song, role)}'
                          for role, path in staged.items()}
    pages = {f['sha256']: f['pages'] for f in prior.get('files', []) if f.get('pages')}
    return render_library(library, entries, row_source=rows, cached_pages=pages, reported=reported,
                          relative_paths=relative_paths, archive_library=library)
