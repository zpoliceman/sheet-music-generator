"""同一首歌的自动制谱只保留三版。只有登记过、内容仍一致的数据可以进入回收站。"""
from contextlib import contextmanager
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import quote, unquote
import uuid

from recycle_generated import recycle
from returned_catalogue import HOST_PREFIX, PDF_ROLES, ROLE_SUFFIXES, html_row, new_row
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
from workspace_location import local_path

LIMIT = 3
FOLDERS = ('成品乐谱', '可编辑工程', '程序生成的文本', '试听')


def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def fingerprint(folder):
    """用户增加或改过文件时，整份保留。跳过由桌面程序频繁更新的几个状态文件。"""
    total = hashlib.sha256()
    for parent, dirs, files in os.walk(folder, onerror=lambda e: fail(e)):
        for name in dirs + files:
            p = Path(parent) / name
            if p.is_symlink() or getattr(p.lstat(), 'st_file_attributes', 0) & 1024:
                raise ValueError('含兼容入口：' + str(p))
        for name in sorted(files):
            p = Path(parent) / name
            key = p.relative_to(folder).as_posix()
            if key in ('editor/server.json', 'editor/server.log'):
                continue
            if key == 'task.json':
                settings = load(p)
                settings.pop('last_export', None)
                value = json.dumps(settings, sort_keys=True).encode()
            else:
                value = digest(p).encode()
            total.update(key.encode() + b'\0' + value + b'\0')
        dirs.sort()
    return total.hexdigest()


def fail(error):
    raise error


def atomic(path, text):
    tmp = path.with_name(path.name + '.' + uuid.uuid4().hex + '.tmp')
    tmp.write_text(text, encoding='utf8')
    os.replace(tmp, path)


@contextmanager
def locked(folder):
    if os.name == 'nt':
        import msvcrt
    else:
        import fcntl
    folder.mkdir(exist_ok=True, parents=True)
    with (folder / '登记.lock').open('a+b') as stream:
        if stream.tell() == 0:
            stream.write(b'0')
            stream.flush()
        deadline = time.monotonic() + 180
        while True:
            stream.seek(0)
            try:
                if os.name == 'nt':
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(.15)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == 'nt':
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream, fcntl.LOCK_UN)


def state_file(root, song):
    return root / '程序/data/谱子版本' / (hashlib.sha256(song.encode()).hexdigest() + '.json')


def load(path):
    return json.loads(path.read_bytes())


def store(path, value):
    atomic(path, json.dumps(value, ensure_ascii=False, indent=1))


def owned(root, song, folder):
    """只管理该歌中文目录里的自动产物。另选的导出位置和手存弹法归用户。"""
    try:
        rel = folder.relative_to(root)
    except ValueError:
        return False
    if rel.parts[:4] == ('程序','HTML','runtime','desktop_exports') and len(rel.parts)==5:
        if folder.resolve()!=folder or not re.fullmatch(r'review_\d+_\d{8}_\d{6}',folder.name):
            return False
        manifest = folder/'files/desktop_export.json'
        if not manifest.is_file():
            return False
        receipt=load(manifest)
        source=local_path(receipt.get('source',''),root/'程序').resolve()
        return (receipt.get('passed') is True and source.is_relative_to(root/'可编辑工程'/song)
                and all(f.name in {'files','prepared_guitar','prepared_vocal','打印.log'} for f in folder.iterdir()))
    return (len(rel.parts) >= 3 and rel.parts[0] in FOLDERS and rel.parts[1] == song
            and rel.parts[2] not in ('', '.', '..') and folder.resolve() == folder
            and 'saved' not in rel.parts and not any((folder / 'editor/saved').glob('*')))


def asset(root, song, folder):
    if not folder.is_dir() or not owned(root, song, folder):
        return {}
    try:
        return {folder.relative_to(root).as_posix(): fingerprint(folder)}
    except ValueError:
        return {}


def edition(root, song, project, auxiliary):
    project = project.resolve(strict=True)
    result = dict(project=project.relative_to(root).as_posix(), sha256=digest(project), assets={}, outputs={})
    if project.parent.name == 'score' and not any((project.parent.parent/'editor/saved').glob('*')):
        job = project.parent.parent
        allowed = {'score','arrangement','生成.log','task.json','inputs','audio','lyrics','melody','refined','reports',
                   'editor','attempts','separated','transcription'}
        if all(p.name in allowed for p in job.iterdir()):
            result['assets'].update(asset(root, song, job))
    for folder in auxiliary:
        result['assets'].update(asset(root, song, folder))
    return result


def refresh_catalogue(root, song, pdfs, output=None):
    path = root / '全部乐谱.html'
    if not pdfs or not path.is_file():
        return
    assert len(pdfs) == 2 and all((root / f).is_file() for f, _ in pdfs)
    text = path.read_text('utf-8-sig')
    if '</tbody>' not in text:
        raise ValueError('全部乐谱入口缺少歌曲列表。')
    pdfs = sorted(pdfs, key=lambda row: '吉他' not in Path(row[0]).name)
    records = {role: dict(path=f, pages=pages) for role, (f, pages) in zip(PDF_ROLES, pdfs)}
    if output:
        for role, suffix in ROLE_SUFFIXES.items():
            if role in PDF_ROLES:
                continue
            files = list((root / output).glob('*_' + suffix))
            if len(files) == 1:
                records[role] = dict(path=files[0].relative_to(root).as_posix())

    def local_row(first_cell, tail=''):
        if records.keys() == ROLE_SUFFIXES.keys():
            return html_row(song, first_cell, records, '')
        first_cell = re.sub(r' data-score-key="[^"]*"', '', first_cell, count=1)
        first_cell = first_cell.replace('<tr ', f'<tr data-score-key="{html.escape(song, quote=True)}" ', 1)
        cells = []
        for (f, pages), part, label in zip(pdfs, ('guitar', 'vocal'), ('吉他谱', '简谱')):
            caption = f'打开{song}的{label}' + (f'，共{pages}页' if pages else '')
            cells.append(f'<td><a data-part="{part}" href="{quote(f)}" aria-label="{html.escape(caption, quote=True)}" '
                         f'target="_blank" rel="noopener">{label}</a></td>')
        return first_cell + ''.join(cells) + tail + '</tr>'

    rows = re.finditer(r'<tr\b[^>]*>.*?</tr>', text, flags=re.S)
    prefix = '成品乐谱/' + song + '/'
    for match in rows:
        row = match[0]
        key = re.search(r' data-score-key="([^"]*)"', row.split('>', 1)[0])
        links = [unquote(f) for f in re.findall(r'href="([^"]+)"', row)]
        if not (key and html.unescape(key[1]) == song or any(f.startswith(prefix) for f in links)):
            continue
        if any(f.startswith(HOST_PREFIX) for f in links):
            return
        cells = list(re.finditer(r'</td>', row))
        replacement = local_row(row[:cells[0].end()], row[cells[2].end():-5])
        text = text[:match.start()] + replacement + text[match.end():]
        break
    else:
        text = text.replace('</tbody>', local_row(new_row(song)) + '\n</tbody>', 1)
    atomic(path, text)


def dependencies(root, active, pending):
    """兼容旧工程里的绝对路径。手工另存的谱和仍可打开的任务也参与核对。"""
    needed = set()
    if not pending:
        return needed
    docs = {root/r['project'] for r in active}
    for song in (root/'可编辑工程').glob('*'):
        for job in song.glob('*'):
            docs.update((job/'editor/saved').glob('*/*.json'))
            task = job/'task.json'
            if task.is_file():
                j = load(task)
                if j.get('status')=='running':
                    needed.update(p for p in pending if p.is_relative_to(job.resolve()))
                if job.resolve() in pending:
                    continue
                docs.add(task)
                if j.get('project_path'):
                    p = local_path(j['project_path'],root/'程序').resolve()
                    if p.is_file():
                        docs.add(p)
    patterns = {}
    for folder in pending:
        rel = folder.relative_to(root)
        parts = rel.parts[1:]
        if re.fullmatch(r'\d{8}_\d{6}_[0-9a-f]{8}',parts[-1]):
            patterns[folder] = [parts[-1].encode()]
        else:
            variants = set()
            for sep in ('/',chr(92)):
                base = sep.join(parts)
                for ascii_only in (False,True):
                    token = json.dumps(base,ensure_ascii=ascii_only)[1:-1]
                    variants.update((token+end).encode() for end in ('"', '/', chr(92)))
            patterns[folder] = variants
    for doc in docs:
        if not doc.is_file():
            raise ValueError('保留版本找不到工程：'+str(doc))
        data = doc.read_bytes()
        for folder, strings in patterns.items():
            if doc.is_relative_to(folder) or any(s in data for s in strings):
                needed.add(folder)
    return needed


def prune(root, state, all_states, retire):
    active = [r for s in all_states for r in s['versions']]
    used = {root/f for r in active for f in r['assets']}
    used.update(root/r['project'] for r in active)
    for r in active:
        used.update(root/f for f in r['outputs'].values())
    waiting = state['pending']
    pending_projects = {root/f for f in waiting if Path(f).parts[0]=='可编辑工程' and (root/f).is_dir()}
    needed = dependencies(root, active, pending_projects)
    index = root/'全部乐谱.html'
    linked = {root/unquote(f) for f in re.findall(r'href="([^"]+)"',index.read_text('utf-8-sig'))} if index.exists() else set()
    for name, signature in list(waiting.items()):
        folder = root/name
        if not folder.exists():
            del waiting[name]
            continue
        if (not owned(root,state['song'],folder) or any(p.is_relative_to(folder) for p in used|needed|linked)
                or any(folder.is_relative_to(p) for p in used)):
            continue
        if fingerprint(folder) != signature:
            continue
        retire(folder)
        del waiting[name]


def register(root, song, project, auxiliary=(), output=None, pdfs=(), kind='pdf', retire=recycle, scratch=None):
    root = Path(root).resolve()
    project = Path(project).resolve(strict=True)
    if 'saved' in project.relative_to(root).parts:
        return
    if output:
        output = Path(output).resolve(strict=True)
        if not output.is_dir():
            raise ValueError('找不到本次导出的目录。')
        if pdfs:
            if len(pdfs) != 2 or len({Path(f).resolve() for f,_ in pdfs}) != 2:
                raise ValueError('本次导出的两份谱不完整。')
            for file, _ in pdfs:
                if not Path(file).resolve(strict=True).is_relative_to(output):
                    raise ValueError('成品谱不在本次导出目录内。')
                with Path(file).open('rb') as stream:
                    if stream.read(5)!=b'%PDF-':
                        raise ValueError('成品谱文件无法识别。')
    path = state_file(root, song)
    with locked(path.parent):
        state = load(path) if path.exists() else dict(song=song,versions=[],pending={})
        versions = state['versions']
        key = project.relative_to(root).as_posix()
        sha = digest(project)
        record = next((r for r in versions if (r['project'],r['sha256']) == (key,sha)), None)
        if record is None:
            record = edition(root,song,project,auxiliary)
            versions.insert(0,record)
        else:
            for folder in auxiliary:
                for name, sig in asset(root,song,Path(folder)).items():
                    record['assets'].setdefault(name,sig)
        if output and output.parent == root/'成品乐谱'/song and owned(root,song,output):
            out = Path(output).relative_to(root).as_posix()
            slot = 'pdf' if pdfs else kind
            previous = record['outputs'].get(slot)
            if previous and previous != out and previous in record['assets']:
                state['pending'][previous] = record['assets'].pop(previous)
            for name,sig in asset(root,song,output).items():
                record['assets'].setdefault(name,sig)
            record['outputs'][slot] = out
            if pdfs:
                record['pdfs'] = [[Path(f).relative_to(root).as_posix(),p] for f,p in pdfs]
        if scratch and owned(root,song,scratch):
            previous=record.get('scratch')
            name=scratch.relative_to(root).as_posix()
            if previous and previous!=name and previous in record['assets']:
                state['pending'][previous]=record['assets'].pop(previous)
            record['assets'].update(asset(root,song,scratch))
            record['scratch']=name
        while len(versions)>LIMIT:
            expired=versions.pop()
            state['pending'].update(expired['assets'])
        # Commit the retry list before changing the catalogue or moving an old version.
        store(path,state)
        latest = next((r for r in versions if r.get('pdfs')), None)
        if latest:
            refresh_catalogue(root, song, latest['pdfs'], latest['outputs'].get('pdf'))
        if state['pending']:
            all_states = [load(f) for f in path.parent.glob('*.json')]
            prune(root,state,all_states,retire)
            store(path,state)
