"""保存每次成功导出的两份 PDF，生成供查看端下载的静态目录。"""
from contextlib import contextmanager
from datetime import datetime
import fcntl
import hashlib
from html import escape
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from urllib.parse import quote


@contextmanager
def delivery_lock(root):
    root.mkdir(parents=True, exist_ok=True)
    with (root / '.lock').open('a') as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def publish(workspace, song, target, pdfs, *, page_counts=None):
    root = Path(workspace) / '主机回传'
    library = root / '乐谱'
    files = sorted(Path(item) for item in pdfs)
    if len(files) != 2 or any(file.suffix.lower() != '.pdf' or not file.is_file() for file in files):
        raise ValueError('回传需要一份吉他 PDF 和一份人声 PDF')
    roles = ['吉他伴奏谱' if '吉他' in f.name else '人声简谱' for f in files]
    if len(set(roles)) != 2:
        raise ValueError('两份成品的谱种相同')
    label = re.sub(r'[^\w .（）()-]', '_', song).strip(' .')[:80] or '乐谱'
    with delivery_lock(root):
        library.mkdir(exist_ok=True)
        dest = library / label
        # Stage every changed role before replacing either PDF. Unchanged files retain their inode.
        with TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp)
            changes = []
            for role, source in zip(roles, files):
                target_pdf = dest / (role + '.pdf')
                digest = hashlib.sha256(source.read_bytes()).digest()
                if target_pdf.is_file() and hashlib.sha256(target_pdf.read_bytes()).digest() == digest:
                    continue
                new = stage / target_pdf.name
                # Legacy pairs already in the return archive can be reused without a second copy.
                if source.resolve().is_relative_to(library.resolve()):
                    try:
                        os.link(source,new)
                    except OSError:
                        shutil.copyfile(source,new)
                else:
                    shutil.copyfile(source,new)
                if hashlib.sha256(new.read_bytes()).digest() != digest:
                    raise IOError('回传暂存文件校验失败')
                changes.append((new,target_pdf))
            dest.mkdir(exist_ok=True)
            applied = []
            try:
                for new,target_pdf in changes:
                    backup = stage / (target_pdf.name + '.old')
                    if target_pdf.is_file():
                        os.link(target_pdf,backup)
                    new.replace(target_pdf)
                    applied.append((target_pdf,backup))
                from returned_catalogue import write_snapshot
                reported = {dest/(role+'.pdf'):page_counts[file] for role,file in zip(roles,files)} if page_counts else {}
                write_snapshot(Path(workspace),label,reported)
            except BaseException:
                for file,backup in reversed(applied):
                    if backup.exists(): backup.replace(file)
                    else: file.unlink()
                if not any(dest.iterdir()):dest.rmdir()
                raise
        rows = []
        for entry in sorted(library.iterdir(), reverse=True):
            from returned_catalogue import VERSION
            title = entry.name.rsplit(' ', 1)[0] if VERSION.fullmatch(entry.name) else entry.name
            links = '　'.join('<a href="' + quote('乐谱/'+entry.name+'/'+role+'.pdf') + '">' + role + '</a>' for role in ['吉他伴奏谱','人声简谱'])
            rows.append('<tr><td>'+escape(title)+'</td><td>'+links+'</td></tr>')
        document = ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
                    '<title>服务器回传的乐谱</title><style>body{font:16px/1.65 system-ui,sans-serif;color:#172b2b;max-width:900px;margin:3em auto;padding:0 1em}'
                    'td{padding:.75em .35em;border-bottom:1px solid #ddd}a{color:#145b53}table{width:100%}</style>'
                    '<h1>服务器回传的乐谱</h1><p>最近导出的版本排在最上面。</p><table>'+''.join(rows)+'</table></html>')
        temporary = root / '查阅.tmp'
        temporary.write_text(document,encoding='utf-8')
        os.replace(temporary,root / '查阅.html')

