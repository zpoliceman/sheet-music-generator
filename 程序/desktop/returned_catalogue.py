"""生成兼容双谱、七件套和十件套的正式回传清单和离线查谱页面。"""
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
PIANO_SUFFIXES = dict(piano_pdf='钢琴弹唱谱.pdf', piano_midi='钢琴弹唱谱.mid', piano_audio='钢琴弹唱谱.mp3')
# Existing v2 workers export mix_audio. The identical original track is named original_audio in v3.
V3_SUFFIXES = {('original_audio' if k=='mix_audio' else k):v for k,v in ROLE_SUFFIXES.items()} | PIANO_SUFFIXES
SUFFIXES = ROLE_SUFFIXES | V3_SUFFIXES
ALL_PDFS = (*PDF_ROLES, 'piano_pdf')
BY_VERSION = {1: {k:ROLE_SUFFIXES[k] for k in PDF_ROLES}, 2: ROLE_SUFFIXES, 3: V3_SUFFIXES}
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
    return f'{label}_{SUFFIXES[role]}'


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
    if role not in ALL_PDFS:
        raise ValueError('未知 PDF 角色：' + role)
    preferred = folder / delivery_filename(delivery_label(song), role)
    names = [SUFFIXES[role]]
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
    suffixes = [SUFFIXES[role]]
    if role == 'guitar_pdf':
        suffixes.append('吉他伴奏谱.pdf')
    if role in ALL_PDFS:
        return any(filename == suffix or filename.endswith('_' + suffix) for suffix in suffixes)
    return filename == delivery_filename(delivery_label(song), role)


FOLLOW_PARTS = ('guitar','piano','vocal')


def follow_id(song):
    from unicodedata import normalize
    return hashlib.sha256(normalize('NFC',song.strip()).encode()).hexdigest()[:16]


def follow_assets(follow):
    yield from follow['runtime']
    for row in follow['songs']:
        for part in row['parts'].values():
            yield from part['images']
            yield dict(path=part['data'],sha256=part['sha256'])
    for row in follow['songs']:
        yield dict(path=row['entry'],sha256=row['entry_sha256'])


def validate_follow(follow, files):
    """Only canonical names derived from the bound score may reach disk."""
    pdfs = {(f['song'],f['role']):f for f in files if f['role'] in ALL_PDFS}
    songs = {s for s,_ in pdfs}
    def check(ok):
        if not ok:
            raise ValueError('跟谱资源路径、版本或摘要与正式清单不符')
    def digest(value):
        check(isinstance(value,str) and re.fullmatch('[0-9a-f]{64}',value))
    check(isinstance(follow,dict) and type(follow.get('version')) is int and follow['version']==1)
    check(isinstance(follow.get('runtime'),list) and len(follow['runtime'])==2)
    expected={'跟谱/runtime/player.css','跟谱/runtime/player.js'}
    for item in follow['runtime']:
        check(isinstance(item,dict) and isinstance(item.get('path'),str) and item['path'] in expected
              and type(item.get('bytes')) is int and item['bytes']>0)
        expected.remove(item['path'])
        digest(item.get('sha256'))
    check(isinstance(follow.get('songs'),list) and len(follow['songs'])==len(songs))
    entries={}
    for row in follow['songs']:
        check(isinstance(row,dict) and isinstance(row.get('song'),str) and row['song'] in songs)
        song=row['song']
        songs.remove(song)
        prefix='跟谱/'+follow_id(song)+'/'
        check(row.get('id')==follow_id(song) and row.get('entry')==prefix+'试听.html')
        digest(row.get('entry_sha256'))
        entries[song]=row['entry']
        check(isinstance(row.get('parts'),dict) and set(row['parts'])==set(FOLLOW_PARTS))
        for key,part in row['parts'].items():
            pdf=pdfs[song,key+'_pdf']
            folder=prefix+key+'/'
            check(isinstance(part,dict) and part.get('data')==folder+'follow_'+key+'.json'
                  and part.get('pdf_sha256')==pdf['sha256'] and isinstance(part.get('images'),list)
                  and len(part['images'])==pdf['pages'])
            digest(part.get('sha256'))
            for i,image in enumerate(part['images'],1):
                check(isinstance(image,dict))
                digest(image.get('sha256'))
                check(image.get('path')==folder+f"p{i:03d}-{image['sha256'][:8]}.webp")
    names=[a['path'].casefold() for a in follow_assets(follow)]
    check(len(names)==len(set(names)))
    return entries


def validate_snapshot(snapshot):
    """Validate all roles and paths without consulting the current filesystem."""
    version = snapshot.get('version')
    files = snapshot.get('files')
    if (type(version) is not int or version not in BY_VERSION or type(snapshot.get('songs')) is not int
            or snapshot['songs'] < 1 or not isinstance(files,list)
            or len(files) != snapshot['songs']*len(BY_VERSION[version])):
        raise ValueError('无效回传版本、曲目数或文件数')
    by_song, paths = {}, set()
    for item in files:
        if not isinstance(item,dict) or not isinstance(item.get('path'),str):
            raise ValueError('缺少回传路径')
        role, song, path = item.get('role'), item.get('song'), item['path']
        parts = path.split('/')
        if version==1 and len(parts)==3:
            folder = VERSION.fullmatch(parts[1])
            song = folder['song'] if folder else parts[1]
            role = 'guitar_pdf' if re.search(r'(?:^|_)吉他(?:伴奏|弹唱)谱\.pdf$',parts[2]) else 'vocal_pdf'
        if (not isinstance(role,str) or role not in BY_VERSION[version] or not isinstance(song,str) or not song
                or path.casefold() in paths or not valid_role_path(song, role, path)
                or (version==3 and path!=f'乐谱/{song}/{delivery_filename(song, role)}')
                or not isinstance(item.get('sha256'),str) or not re.fullmatch(r'[a-f0-9]{64}',item['sha256'])):
            raise ValueError('无效回传项 '+path)
        pages = item.get('pages')
        if role in ALL_PDFS and (type(pages) is not int or pages < 1):
            raise ValueError('无效的 PDF 页数 '+path)
        if role not in ALL_PDFS and 'pages' in item:
            raise ValueError('音频或演奏文件不应登记纸面页数 '+path)
        roles = by_song.setdefault(song, {})
        if role in roles:
            raise ValueError(f'{song} 重复登记 {role}')
        paths.add(path.casefold())
        roles[role] = PurePosixPath(path).parent
    if len(by_song) != snapshot['songs'] or len({k.casefold() for k in by_song}) != len(by_song):
        raise ValueError('回传清单曲目数与登记不符')
    for song, roles in by_song.items():
        if roles.keys() != BY_VERSION[version].keys() or len(set(roles.values())) != 1:
            raise ValueError(f'{song} 成品不完整或目录不一致')
    follow={}
    if 'follow' in snapshot:
        if version!=3:
            raise ValueError('跟谱需要第三版清单')
        follow=validate_follow(snapshot['follow'],files)
    if version==3 and (follow or any(k in snapshot for k in ('html','library_html','history_html'))):
        for field in ('html','library_html','history_html'):
            html=snapshot.get(field)
            if not isinstance(html,str) or hashlib.sha256(html.encode()).hexdigest()!=snapshot.get(field.removesuffix('_html')+'_sha256'):
                raise ValueError('页面缺失或损坏 '+field)
            rows={unescape(re.search(r'data-score-key="([^"]+)"',m[0])[1]):m[0] for m in ROW.finditer(html)}
            if set(rows)!=by_song.keys() or len(ROW.findall(html))!=len(rows):
                raise ValueError('页面曲目不完整')
            if len(re.findall(r'\bdata-follow\s*=',html,re.I))!=len(follow):
                raise ValueError('跟谱入口数量错误')
            for song,entry in follow.items():
                target=quote((RETURN_PREFIX if field=='html' else '')+entry)
                buttons=re.findall(r'<button type="button" data-guitar-audio="[^"]+"[^>]*>',rows[song])
                if (not rows[song].startswith('<tr data-score-key="') or len(buttons)!=1
                        or 'data-part=' in buttons[0] or f' data-follow="{target}"' not in buttons[0]):
                    raise ValueError('跟谱入口与曲目不符 '+song)
            for item in files:
                role=item['role']
                attr={'piano_audio':'data-piano-audio','guitar_audio':'data-guitar-audio',
                      'original_audio':'data-mix-audio','vocals_audio':'data-vocals-audio',
                      'accompaniment_audio':'data-acc-audio'}.get(role,'href')
                uri=quote((RETURN_PREFIX if field=='html' else '')+item['path'])
                if rows[item['song']].count(f'{attr}="{uri}"')!=1:
                    raise ValueError('页面缺少对应文件 '+item['path'])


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
            if role not in records: continue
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


def html_row(song, first_cell, records, prefix, editor=None, follow_entry=None):
    first_cell = re.sub(r' data-score-key="[^"]*"', '', first_cell, count=1)
    first_cell = first_cell.replace('<tr ', f'<tr data-score-key="{escape(song, quote=True)}" ', 1)
    urls = {role: quote(prefix + item['path'].removeprefix('乐谱/')) for role, item in records.items()}
    links = []
    for role, label in zip(ALL_PDFS, ('吉他谱', '简谱','钢琴谱')):
        if role not in records:
            continue
        caption = escape(f"打开{song}的{label}，共{records[role]['pages']}页", quote=True)
        links.append(f'<td><a data-part="{role[:-4]}" href="{urls[role]}" aria-label="{caption}" '
                     f'target="_blank" rel="noopener">{label}</a></td>')
    if 'guitar_midi' in urls:
        attrs = {'guitar':'guitar_audio', 'piano':'piano_audio','acc':'accompaniment_audio',
                 'mix':'original_audio' if 'original_audio' in urls else 'mix_audio', 'vocals':'vocals_audio'}
        tracks = ' '.join(f'data-{attr}-audio="{urls[role]}"' for attr, role in attrs.items() if role in urls)
        piano = 'piano_midi' in urls
        midi = f'data-midi="{urls["guitar_midi"]}"'
        if piano:
            midi += f' data-piano-midi="{urls["piano_midi"]}"'
        if follow_entry:
            midi += f' data-follow="{quote(RETURN_PREFIX+follow_entry)}"'
        downloads = ' '.join(f'<a href="{urls[r]}" download>{label} MIDI</a>'
                             for r,label in [('guitar_midi','吉他'),('piano_midi','钢琴')] if r in urls)
        links.append(f'<td class="audition-cell"><button type="button" {tracks} {midi}>▶ 试听</button> {downloads}</td>')
        if piano:
            link = ''
            if editor:
                if not re.fullmatch('[a-f0-9]{16}',editor):
                    raise ValueError('右手工程编号无效')
                link = (f'<a class="editor" href="http://127.0.0.1:8766/?project={editor}" '
                        'target="_blank" rel="noopener">编辑右手</a>')
            links.append('<td>'+link+'</td>')
    return first_cell + ''.join(links) + '</tr>'


def render_library(library, entries, *, row_source='', cached_pages=None, reported=None,
                   href_prefix=HOST_PREFIX, relative_paths=None, history_source='', archive_library=None, editors=None,
                   follow=None):
    """使用确定的正式文件和页数渲染清单。暂存文件可指明其提交后的相对路径。"""
    library = Path(library)
    row_order = catalogue_rows(row_source) if isinstance(row_source, str) else dict(row_source)
    row_order.update({song: new_row(song) for song in entries if song not in row_order})
    rows, files = [], []
    links={row['song']:row['entry'] for row in follow['songs']} if follow else {}
    version=next((v for v,roles in BY_VERSION.items() if entries and all(e.keys()==roles.keys() for e in entries.values())),None)
    if version is None:
        raise ValueError('成品角色不齐全或曲目版本不同')
    for song, first_cell in row_order.items():
        if song not in entries:
            continue
        roles = entries[song]
        records = {}
        for role in BY_VERSION[version]:
            path = Path(roles[role])
            if not path.is_file():
                raise FileNotFoundError(f'{song} 缺少正式文件 {role}：{path}')
            rel = (relative_paths or {}).get(path)
            if rel is None:
                rel = '乐谱/' + path.relative_to(library).as_posix()
            checksum = file_digest(path)
            item = dict(song=song, role=role, path=rel, sha256=checksum)
            if role in ALL_PDFS:
                item['pages'] = ((reported or {}).get(path) or (cached_pages or {}).get(checksum)
                                 or pdf_pages(path))
            records[role] = item
        files.extend(records.values())
        rows.append(html_row(song, first_cell, records, href_prefix, (editors or {}).get(song),links.get(song)))
    if not rows:
        raise ValueError('尚无完整的成品可供查阅')
    template = Path(__file__).with_name('returned_catalogue.html').read_text('utf-8')
    if version<3:
        template=template.replace('<th scope="col">钢琴谱</th>','').replace('<th scope="col">吉他右手</th>','')
        template=re.sub(r'<[^>]* data-piano-only[^>]*>.*?</(?:button|label|a|p)>','',template)
        template=template.replace('五轨','四轨')
    if version==1:
        template=template.replace('<th scope="col">试听与 MIDI</th>', '')
    markup = BODY.sub(lambda m: m[1] + '\n' + '\n'.join(rows) + '\n' + m[2], template, count=1)
    markup = markup.replace('id="count" role="status">共 0 首', f'id="count" role="status">共 {len(rows)} 首')
    history = history_document(files, history_source=history_source, archive_library=archive_library)
    if version==3:
        archive=re.search(r'<h2>历史版本</h2>.*?</table>', history, re.S)
        history=render_relative_catalogue(markup).replace('全部乐谱 · 弦页制谱','查阅 · 弦页制谱').replace(
            '<h1>全部乐谱</h1>', '<h1>查阅乐谱</h1>').replace('href="查阅.html">查看服务器最近传回的乐谱',
            'href="全部乐谱.html">回到全部乐谱')
        if archive:
            history=history.replace('</main>',archive[0]+'</main>')
    snapshot = dict(version=version, songs=len(rows), files=files, html=markup,
                    library_html=render_relative_catalogue(markup), history_html=history,
                    history_sha256=hashlib.sha256(history.encode('utf-8')).hexdigest())
    if version==3:
        snapshot.update(editors=editors or {},html_sha256=hashlib.sha256(markup.encode()).hexdigest(),
                        library_sha256=hashlib.sha256(snapshot['library_html'].encode()).hexdigest())
    if follow is not None:
        snapshot['follow']=follow
    validate_snapshot(snapshot)
    return snapshot


def render_snapshot(workspace, current_song=None, reported=None, *, staged=None, follow=None):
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
    bound = 'follow' in prior or follow is not None
    for folder in (() if bound else library.iterdir()):
        if not folder.is_dir():
            continue
        if folder.name in rows:
            latest[folder.name] = (('9999', 0, folder.name), folder)
        elif (version := VERSION.fullmatch(folder.name)) and version['song'] in rows:
            order = (version['stamp'], folder.stat().st_mtime_ns, folder.name)
            song = version['song']
            if song not in latest or order > latest[song][0]:
                latest[song] = (order, folder)
    if bound and prior:
        validate_snapshot(prior)
        latest={f['song']:(None,library/f['song']) for f in prior['files']}
    if current_song and not staged:
        latest[current_song] = (('9999', 0, current_song), library / current_song)
    if prior_rows.keys() - latest.keys() - ({current_song} if staged else set()):
        raise ValueError('缺少上次已回传的曲目，保留原索引')
    version = 3 if prior.get('version')==3 or (staged and 'piano_pdf' in staged) else 2
    entries = {}
    for song, (_, folder) in latest.items():
        if song == current_song and staged:
            continue
        entries[song] = {
            role: (role_pdf(folder, song, role) if role in ALL_PDFS
                   else folder / delivery_filename(delivery_label(song), role))
            for role in BY_VERSION[version]
        }
    relative_paths = {}
    if staged:
        if version==3 and 'piano_pdf' not in staged:
            staged={('original_audio' if k=='mix_audio' else k):v for k,v in staged.items()}
            for role in PIANO_SUFFIXES:
                staged[role]=library/current_song/delivery_filename(current_song,role)
        entries[current_song] = staged
        relative_paths = {path: f'乐谱/{current_song}/{delivery_filename(current_song, role)}'
                          for role, path in staged.items()}
    pages = {f['sha256']: f['pages'] for f in prior.get('files', []) if f.get('pages')}
    return render_library(library, entries, row_source=rows, cached_pages=pages, reported=reported,
                          relative_paths=relative_paths, archive_library=None if bound else library,
                          history_source=prior.get('history_html','') if bound else '', editors=prior.get("editors"),
                          follow=prior.get('follow') if follow is None else follow)
