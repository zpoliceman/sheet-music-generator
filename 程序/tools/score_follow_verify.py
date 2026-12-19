"""Check the official image binding, performance route, ink and overlays."""
from hashlib import sha256
from statistics import median
import math

import numpy as np
import pypdfium2 as pdfium
from PIL import Image, ImageChops, ImageDraw, ImageFilter

from score_follow_schema import require, validate
from score_follow_render import pixels, SCALE, MAX_BYTES

MM = 25.4/72


def check_binding(data, pdf, directory):
    require(sha256(pdf.read_bytes()).hexdigest()==data['pdf_sha256'],'正式 PDF 已变化')
    doc = pdfium.PdfDocument(str(pdf))
    try:
        require(len(doc)==len(data['pages']), '正式页数不符')
        for i,p in enumerate(data['pages']):
            w,h = doc.get_page_size(i)
            require((p['page'],p['width_mm'],p['height_mm'])==(i+1,w*25.4/72,h*25.4/72)
                    and (p['width_px'],p['height_px'])==(math.ceil(w*SCALE),math.ceil(h*SCALE)),
                    '正式 PDF 尺寸不符')
            name = f"p{i+1:03d}-{p['sha256'][:8]}.webp"
            require(name==p['image'],'谱图文件名不符')
            path = directory/name
            require(path.stat().st_size<=MAX_BYTES and sha256(path.read_bytes()).hexdigest()==p['sha256'],
                    '谱图体积或摘要不符')
            with Image.open(path) as im:
                require(im.format=='WEBP' and im.size==(p['width_px'],p['height_px'])
                        and im.convert('RGB').tobytes()==pixels(doc,i).tobytes(),'正式谱图像素不符')
    finally:
        doc.close()


def difference(a,b):
    require(a.size==b.size,'重放尺寸不同')
    da,db = [sha256(x.tobytes()).hexdigest() for x in (a,b)]
    report = dict(official=da,replay=db,exact=da==db)
    if da!=db:
        delta = ImageChops.difference(a,b)
        diff = np.max(np.asarray(delta),axis=2)
        # Localize possible antialiasing changes. Require a common edge
        # within one pixel in both images, with no movement of the ink mask.
        ga,gb = a.convert('L'),b.convert('L')
        def edge(im):
            return np.asarray(im.filter(ImageFilter.MaxFilter(3))) != np.asarray(im.filter(ImageFilter.MinFilter(3)))
        aa = (diff>0) & edge(ga) & edge(gb) & ((np.asarray(ga)<128)==(np.asarray(gb)<128))
        report.update(edge_candidates=int(aa.sum()),edge_bbox=Image.fromarray(aa).getbbox(),
                      non_edge_bbox=Image.fromarray((diff>0)&~aa).getbbox())
        mask = diff>16
        ys,xs = np.nonzero(mask)
        report.update(diff_bbox=delta.getbbox(),changed_pixels=int(np.count_nonzero(diff)),
                      low_contrast_pixels=int(np.count_nonzero((diff>0)&~mask)),
                      strong_bbox=[int(xs.min()),int(ys.min()),int(xs.max()+1),int(ys.max()+1)]
                      if len(xs) else None)
    return report


def _rules(page,part):
    # PDFium reports a stroked path expanded on both sides. Subtract its
    # horizontal extent to recover the endpoints of a vertical SVG rule.
    w,h = page.get_size()
    lines = []
    for obj in page.get_objects():
        if obj.type != pdfium.raw.FPDF_PAGEOBJ_PATH:
            continue
        l,b,r,t = obj.get_bounds()
        width = r-l
        length = t-b-width
        if part=='piano':
            if not (.1<width<2 and 15<length<190):
                continue
        elif not (1.45<width<4 and abs(length-(30 if part=='guitar' else 22))<1.5):
            continue
        lines.append(((l+r)/2/w,(h-(t+b)/2)/h,length/h))
    return lines


def _measure(page,rows,part):
    lines = _rules(page,part)
    w,h = (x*MM for x in page.get_size())
    out = []
    for row in rows:
        edges = []
        for bar in row['bars']:
            l,t,r,b = bar['rect']
            if part=='piano':
                t,b = bar['staves_y'][0]
            for x in (l,r):
                if edges and abs(x-edges[-1][0])*w<.01 and abs(t-edges[-1][1])*h<.01:
                    continue
                edges.append((x,t,b))
        matches = []
        for x,t,b in edges:
            candidates = [(u,v,length) for u,v,length in lines
                          if abs(u-x)*w<2 and abs(v-(t+b)/2)*h<8 and abs(length-(b-t))*h<.5]
            if part=='piano' and not candidates:
                # The opening vertical connector spans all three staves.
                candidates = [(u,v-length/2+(b-t)/2,b-t) for u,v,length in lines
                              if abs(u-x)*w<1 and abs(v-length/2-t)*h<1 and length>b-t]
            require(candidates,f'第 {bar["number"]} 小节所在谱行缺少匹配实印线 {x:.5f},{t:.5f}')
            u,v,length = min(candidates,key=lambda c:abs(c[0]-x)*w+abs(c[1]-(t+b)/2)*h)
            matches.append((u,v,length,x,(t+b)/2,b-t))
        require(len(set((u,v) for u,v,*_ in matches))==len(edges),'两条边界匹配同一条实印线')
        out.append(matches)
    return out


def _translate(row,dx,dy):
    def move(box):
        box[0]+=dx
        box[2]+=dx
        box[1]+=dy
        box[3]+=dy
    move(row['bbox'])
    for bar in row['bars']:
        for layer in [bar,*bar.get('voices',[]),*bar.get('variants',[])]:
            move(layer['rect'])
            for hit in layer['hits']:
                hit[1]+=dx
                hit[2]+=dy
                hit[3]+=dy
        for staff in bar.get('staves_y',[]):
            staff[0]+=dy
            staff[1]+=dy


def compare(official,replayed,part,raw):
    a,b = [pdfium.PdfDocument(str(path)) for path in (official,replayed)]
    checks = []
    try:
        require(len(a)==len(b)==len(raw),'重放页数不同')
        for i,rows in enumerate(raw):
            require(a.get_page_size(i)==b.get_page_size(i),'重放纸张尺寸不同')
            entry = difference(pixels(a,i),pixels(b,i))
            entry.update(page=i+1,rows=len(rows),rules=0,raw_x_mm=0.,raw_y_mm=0.,residual_mm=0.)
            p,q = a[i],b[i]
            w,h = (x*MM for x in p.get_size())
            printed = _measure(p,rows,part)
            replay = _measure(q,rows,part)
            for row,ref,other in zip(rows,printed,replay,strict=True):
                # A single rigid translation per physical system compensates
                # for Chrome's page origin and font-dependent vertical spacing.
                dx = median(u-x for u,v,_,x,y,_ in ref)
                dy = median(v-y for u,v,_,x,y,_ in ref)
                for (u,v,l,x,y,height),(s,t,m,*_) in zip(ref,other,strict=True):
                    entry['rules']+=1
                    entry['raw_x_mm']=max(entry['raw_x_mm'],abs(u-s)*w)
                    entry['raw_y_mm']=max(entry['raw_y_mm'],(abs(v-t)+abs(l-m)/2)*h)
                    entry['residual_mm']=max(entry['residual_mm'],abs(u-x-dx)*w,
                                             (abs(v-y-dy)+abs(l-height)/2)*h)
                _translate(row,dx,dy)
            checks.append(entry)
            p.close()
            q.close()
    finally:
        a.close()
        b.close()
    return checks


def overlay(data,directory,page,output):
    p = data['pages'][page-1]
    with Image.open(directory/p['image']) as im:
        image = im.convert('RGB')
    w,h = image.size
    draw = ImageDraw.Draw(image,'RGBA')
    def rect(box):
        return [round(v*(w if i%2==0 else h)) for i,v in enumerate(box)]
    seen = set()
    for v in data['visits']:
        if v['page']!=page:
            continue
        key = tuple(v['measure_bbox'])
        if key not in seen:
            draw.rectangle(rect(key),fill=(0,165,196,18),outline=(0,112,165,170),width=3)
            seen.add(key)
        band = v['variant_bbox'] or v['tab_bbox'] or v['vocal_bbox']
        if data['part']=='piano':
            band = v['rule_bbox']
        for _,x in v['anchors']:
            draw.line((x*w,band[1]*h,x*w,band[3]*h),fill=(230,92,20,150),width=2)
        if v['vocal_bbox']:
            draw.rectangle(rect(v['vocal_bbox']),outline=(22,145,74,210),width=3)
        if v['variant_bbox']:
            draw.rectangle(rect(v['variant_bbox']),outline=(129,54,180,210),width=3)
    image.save(output)


def verify(source,data,directory,checks,*,exact=False,registered=False):
    part=data['part']
    check_binding(data,source.paths[part+'_pdf'],directory)
    validate(data,source)
    require([c['rows'] for c in checks]==data['systems_per_page'],'页内谱行数不符')
    for c in checks:
        require((c['rules']>0 or c['rows']==0 and c['exact']) and c['residual_mm']<.5,'坐标偏差达到 0.5 mm')
        require(c['raw_x_mm']<.5 and (registered or c['raw_y_mm']<.5),'重放偏差达到 0.5 mm')
        require(not exact or c['exact'],'重放像素不同')
