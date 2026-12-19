"""Independent Poppler/cmap checks on every printed page, including the physical staff height."""
from collections import Counter
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import subprocess
import sys
import unicodedata

from fontTools.ttLib import TTFont
from PIL import Image
import numpy as np


def run(*args):
    return subprocess.check_output([str(x) for x in args])


def glyphs(family):
    file, face = run('fc-match','-f','%{file}|%{index}',family).decode().split('|')
    with TTFont(file, fontNumber=int(face), lazy=True) as font:
        return set(font.getBestCmap())


def characters(s):
    return Counter(c for c in unicodedata.normalize('NFKC', s) if not c.isspace())


def check_fonts(text):
    support = glyphs('Noto Sans CJK SC') | glyphs('DejaVu Sans') | glyphs('Liberation Sans')
    accidental = glyphs('DejaVu Sans:style=Bold')
    missing = {c for c in text if not c.isspace() and ord(c) not in support}
    missing.update(c for c in '♭♯♮' if ord(c) not in accidental)
    if missing:
        raise ValueError(('字体缺字', missing))


def raster(pdf, index):
    raw = run('pdftoppm','-singlefile','-gray','-r',180,'-f',index,'-l',index,pdf)
    pixels = np.asarray(Image.open(BytesIO(raw)))
    h,w = pixels.shape
    ink = pixels<190
    ys,xs = np.nonzero(ink)
    mm = 25.4/180
    if not len(ys):
        raise ValueError(('空白页',index))
    margins = np.array([xs.min(), w-xs.max()-1, ys.min(),h-ys.max()-1])*mm
    if min(margins)<11.9:
        raise ValueError(('页面边距',index,margins))
    # Detect five long, almost equally spaced strokes. Do not count header/footer rules.
    y = np.flatnonzero((pixels<212).mean(axis=1)>.60)
    stripes = np.array([a.mean() for a in np.split(y, np.where(np.diff(y)>1)[0]+1) if len(a)])
    staves = []
    for i in range(len(stripes)-4):
        group = stripes[i:i+5]
        if np.all((np.diff(group)*mm>1.35) & (np.diff(group)*mm<1.88)):
            staves.append(group)
    if len(staves)!=9:
        raise ValueError(('谱表数',index,len(staves),stripes))
    heights = [(row[-1]-row[0])*mm for row in staves]
    if min(heights)<6 or max(heights)>6.8:
        raise ValueError(('谱表高度',index,heights))
    return dict(page=index, min_mm=round(min(heights),3), max_mm=round(max(heights),3),
                margins_mm=[round(float(v),2) for v in margins], ink_fraction=round(float(ink.mean()),4))


def audit_pdf(folder):
    pdf = folder/'钢琴弹唱谱.pdf'
    music = json.loads((folder/'music.json').read_bytes())
    geom = json.loads((folder/'geometry.json').read_bytes())
    if geom['warnings'] or geom['barError']>.2 or geom['minStaff']<6:
        raise ValueError(('几何碰撞或谱表', geom['warnings'][:3]))
    if (geom['count'], geom['chords'], geom['fingers']) != tuple(
            music['xml'][k] for k in ('pitched','harmonies','fingering')):
        raise ValueError('矢量层遗漏音符、指法或和弦')
    meta=run('pdfinfo',pdf).decode()
    count=int(re.search(r'Pages:\s+(\d+)',meta)[1])
    if count!=music['pages'] or count!=len(geom['pages']) or '(A4)' not in meta:
        raise ValueError('页数或纸型不符')
    fonts = run('pdffonts',pdf).decode().splitlines()[2:]
    if not fonts or any(not re.search(r'yes\s+yes\s+yes\s+',row) for row in fonts):
        raise ValueError('缺少嵌入字体或 Unicode 字符映射')
    check_fonts(''.join(p['expected'] for p in geom['pages']))
    pages=run('pdftotext','-raw',pdf,'-').decode().split('\f')
    result=[]
    for i,row in enumerate(geom['pages'],1):
        ref, actual = characters(row['expected']), characters(pages[i-1])
        if ref != actual or set(actual) & set('□�▯■'):
            raise ValueError(('印后字符差异',i,ref-actual,actual-ref))
        result.append(raster(pdf,i))
    music.update(geometry={k:v for k,v in geom.items() if k not in ('pages','warnings')},
                 page_checks=result, collisions=len(geom['warnings']), missing_glyphs=0,
                 pdf_min_staff_mm=min(r['min_mm'] for r in result),
                 pdf_max_staff_mm=max(r['max_mm'] for r in result))
    music.update(json.loads((folder/'audio.json').read_bytes()))
    music['files']={p.suffix:dict(size=p.stat().st_size, sha256=sha256(p.read_bytes()).hexdigest())
                    for p in folder.glob('钢琴弹唱谱.*')}
    if set(music['files'])!={'.mid','.mp3','.pdf','.mxl','.musicxml'}:
        raise ValueError('缺少试产物')
    (folder/'audit.json').write_text(json.dumps(music,indent=2,ensure_ascii=False))
    print(folder,count,music['pdf_min_staff_mm'],music['pdf_max_staff_mm'],flush=True)


if __name__ == '__main__':
    for arg in sys.argv[1:]:
        audit_pdf(Path(arg))
