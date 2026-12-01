"""Build the Windows score index from complete versioned PDF deliveries."""
import hashlib
from html import escape, unescape
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import quote, unquote

ROLES = ("吉他伴奏谱", "人声简谱")
HOST_PREFIX = "成品乐谱/服务器回传/乐谱/"
VERSION = re.compile(r"(?P<stamp>\d{4}-\d\d-\d\d \d\d-\d\d-\d\d) (?P<song>.+) [a-f0-9]{20}")
ROW = re.compile(r"<tr\b[^>]*\bdata-search=[^>]*>.*?</tr>", re.S)
BODY = re.compile(r"(<tbody>).*?(</tbody>)", re.S)
SNAPSHOT = "全部乐谱.json"


def catalogue_rows(markup):
    rows = {}
    for match in ROW.finditer(markup):
        row = match[0]
        link = re.search(r'href="([^"]+)"', row)
        if not link:
            raise ValueError("曲目缺少 PDF 链接")
        path = unquote(unescape(link[1]))
        if path.startswith(HOST_PREFIX):
            version = VERSION.fullmatch(path[len(HOST_PREFIX):].split("/")[0])
            label = path[len(HOST_PREFIX):].split("/")[0]
            if not re.fullmatch(r"[\w .（）()-]+",label) or label in (".",".."):
                raise ValueError("回传目录名称无效")
            song = version["song"] if version else label
        else:
            parts = path.split("/")
            if len(parts) < 3 or parts[0] != "成品乐谱":
                raise ValueError("查谱入口未指向成品目录")
            song = parts[1]
        if song in rows:
            raise ValueError("曲目重复：" + song)
        rows[song] = row[:row.index("</td>") + len("</td>")]
    return rows


def new_row(song):
    artist, sep, title = song.partition(" - ")
    if not sep:
        artist, title = "", song
    return (f'<tr data-search="{escape(song.lower(), quote=True)}">'
            f'<td><span class="song">{escape(title)}</span>'
            f'<span class="artist">{escape(artist)}</span></td>')


def render_snapshot(workspace, current_song=None, reported=None):
    root = workspace / "主机回传"
    previous = root / SNAPSHOT
    native = workspace / "全部乐谱.html"
    rows = catalogue_rows(native.read_text("utf-8-sig")) if native.is_file() else {}
    # Preserve the user's display names and the order of already returned songs.
    saved = json.loads(previous.read_bytes()) if previous.is_file() else {}
    prior = catalogue_rows(saved["html"]) if saved else {}
    cached_pages = {f["sha256"]: f["pages"] for f in saved.get("files", []) if f.get("pages")}
    rows = {**prior, **rows}
    if current_song:
        rows.setdefault(current_song, new_row(current_song))
    latest = {}
    for folder in (root / "乐谱").iterdir():
        match = VERSION.fullmatch(folder.name)
        if folder.is_dir() and folder.name in rows:
            latest[folder.name] = (("9999", 0, folder.name), folder)
        elif match and folder.is_dir() and match["song"] in rows:
            order = (match["stamp"], folder.stat().st_mtime_ns, folder.name)
            song = match["song"]
            if song not in latest or order > latest[song][0]:
                latest[song] = (order, folder)
    if prior.keys() - latest.keys():
        raise ValueError("缺少上次已回传的曲目，保留原索引")
    out, files = [], []
    for song, first_cell in rows.items():
        if song not in latest:
            continue
        folder = latest[song][1]
        first_cell = re.sub(r' data-score-key="[^"]*"', "", first_cell, count=1)
        first_cell = first_cell.replace("<tr ", '<tr data-score-key="' + escape(song, quote=True) + '" ', 1)
        links = []
        for role in ROLES:
            filename = role + ".pdf"
            pdf = folder / filename
            rel = "乐谱/" + folder.name + "/" + filename
            with pdf.open("rb") as handle:
                checksum = hashlib.file_digest(handle, "sha256").hexdigest()
            pages = (reported or {}).get(pdf) or cached_pages.get(checksum)
            if not pages:
                info = subprocess.check_output(["pdfinfo", str(pdf)], env={**os.environ, "LC_ALL": "C"})
                match = re.search(rb"(?m)^Pages:\s+(\d+)", info)
                if not match:
                    raise ValueError("无法读取 PDF 页数：" + str(pdf))
                pages = int(match[1])
            if not isinstance(pages, int) or pages < 1:
                raise ValueError("无效的 PDF 页数：" + str(pdf))
            files.append(dict(path=rel, sha256=checksum, pages=pages))
            label = "吉他谱" if role == ROLES[0] else "简谱"
            url = quote(HOST_PREFIX + folder.name + "/" + filename)
            caption = escape(f"打开{song}的{label}，共{pages}页", quote=True)
            links.append(f'<td><a href="{url}" aria-label="{caption}" target="_blank" rel="noopener">{label}</a></td>')
        out.append(first_cell + "".join(links) + "</tr>")
    if not out:
        raise ValueError("尚无完整的成品可供查阅")
    template = Path(__file__).with_name("returned_catalogue.html").read_text("utf-8")
    markup = BODY.sub(lambda m: m[1] + "\n" + "\n".join(out) + "\n" + m[2], template, count=1)
    markup = markup.replace('id="count" role="status">共 0 首', f'id="count" role="status">共 {len(out)} 首')
    return dict(version=1, songs=len(out), html=markup, files=files)


def write_snapshot(workspace, current_song=None, reported=None):
    # Called with the same lock that commits the PDF pair and the history page.
    data = render_snapshot(workspace, current_song, reported)
    path = workspace / "主机回传" / SNAPSHOT
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False), "utf-8")
    os.replace(tmp, path)
