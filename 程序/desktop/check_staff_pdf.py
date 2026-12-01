"""量 PDF 内实印六根弦的位置。命令的退出码可直接用作回归测试。"""
from pathlib import Path
import argparse,json,re,subprocess
from xml.etree import ElementTree as ET
def paper_rows(path):
    number=r'-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
    info=subprocess.check_output(['pdfinfo',str(path)]).decode()
    pages=int(re.search(r'Pages:\s+(\d+)',info)[1]);out=[]
    for pg in range(1,pages+1):
        root=ET.fromstring(subprocess.check_output(['pdftocairo','-f',str(pg),'-l',str(pg),'-svg',str(path),'/dev/stdout']))
        lines=[];grids=[];barlines=[]
        for e in root.iter():
            w=e.get('stroke-width');d=e.get('d','')
            if w not in ('1.35','0.34','0.45','0.9','0.85','3.2') or not re.fullmatch(r'M [^a-zA-DF-Z]+ L [^a-zA-DF-Z]+',d):continue
            xy=list(map(float,re.findall(number,d)))
            if len(xy)!=4:continue
            x,y,z,t=xy;a,b,c,k,h,v=map(float,re.findall(number,e.get('transform','matrix(1,0,0,1,0,0)')))
            if abs(b)+abs(c)>.001:continue
            if w in ('0.85','3.2') and abs(x-z)<.05 and t>y:
                barlines.append((a*x+h,k*y+v,k*t+v))
            if w in ('1.35','0.34') and abs(y-t)<.04 and z>x+1:
                lines.append((k*y+v,a*x+h,a*z+h))
            if (w=='0.45' and abs(x-5)<.06 and abs(y-15)<.06 and abs(t-34)<.06 or
                w=='0.9' and abs(x+27.5)<.08 and abs(y)<.06 and t>33) and abs(x-z)<.05:
                # Both chart templates already encode their intended string and fret spacing.
                # The remaining transform must scale their horizontal and vertical axes equally.
                native_width = 25 if w == '0.45' else 55
                grids.append((k*y+v, abs(a/k), abs(a)*native_width*25.4/72))
        levels=[]
        for y,x,z in sorted(lines):
            if not levels or abs(y-levels[-1][0])>.13:levels.append([y,x,z])
            else:levels[-1][1]=min(levels[-1][1],x);levels[-1][2]=max(levels[-1][2],z)
        if not levels or len(levels)%6:raise ValueError(f'{path} 第{pg}页的六线谱不能逐行识别')
        lower=-1
        for i in range(0,len(levels),6):
            ll=levels[i:i+6]
            charts=[grid for grid in grids if lower<grid[0]<ll[0][0]]
            tops=[top for top, _, _ in charts]
            segments={(round(x,1),round(z,1)) for y,x,z in lines if abs(y-ll[0][0])<.13}
            edges={round(x,1) for x,top,bottom in barlines if abs(top-ll[0][0])<.2 and abs(bottom-ll[-1][0])<.2}
            # A long staff stroke can cover several bars in a performance block.
            # Ordinary TAB draws a separate string segment for each bar.
            bars=sum(1+sum(x+.3<edge<z-.3 for edge in edges) for x,z in segments)
            out.append(dict(page=pg,bars=bars,left=ll[0][1],right=ll[0][2],charts=len(charts),
                            chord_delta=max(tops)-min(tops) if tops else 0,
                            chart_widths_mm=[width for _, _, width in charts],
                            max_chart_aspect_error=max((abs(ratio-1) for _, ratio, _ in charts), default=0.)))
            lower=ll[-1][0]
    return out
def vocal_paper_rows(path):
    """Read complete vocal measure boundaries in printed page coordinates."""
    pages=int(re.search(r'Pages:\s+(\d+)',subprocess.check_output(['pdfinfo',str(path)],text=True))[1])
    number=r'-?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?'
    rows=[]
    for page in range(1,pages+1):
        svg=subprocess.check_output(['pdftocairo','-f',str(page),'-l',str(page),'-svg',str(path),'/dev/stdout'])
        groups={}
        for node in ET.fromstring(svg).iter():
            if node.get('stroke-width')!='3.2':continue
            coords=list(map(float,re.findall(number,node.get('d',''))))
            if len(coords)!=4:continue
            x,y,z,t=coords
            if abs(x-z)>.03 or abs(y-88)>.04 or abs(t-143)>.04:continue
            a,_,_,k,h,v=map(float,re.findall(number,node.get('transform','matrix(1,0,0,1,0,0)')))
            groups.setdefault(round(k*y+v,1),set()).add(round(a*x+h,1))
        rows.extend(dict(page=page,bars=len(edges)-1) for _,edges in sorted(groups.items()))
    return rows

def measure(path, expected_charts=None, row_widths_mm=None):
    rows=paper_rows(path)
    values={k:max(r[k] for r in rows)-min(r[k] for r in rows) for k in ('left','right')}
    values['chord_delta']=max(r['chord_delta'] for r in rows)
    measured=sum(r['charts'] for r in rows)
    aspect_error=max(r['max_chart_aspect_error'] for r in rows)
    width_error = 0.
    if row_widths_mm is not None:
        if len(row_widths_mm) != len(rows):
            raise ValueError('指型图宽度记录与实印谱行数量不符')
        width_error = max((abs(width - expected) for row, expected in zip(rows, row_widths_mm)
                           for width in row['chart_widths_mm']), default=0.)
    passed=(all(r['bars']>=3 for r in rows) and max(values['left'],values['right'])<.75 and values['chord_delta']<.13
            and width_error<=.02 and aspect_error<=.002 and (expected_charts is None or measured==expected_charts))
    return dict(rows=rows,points=values,charts_measured=measured,expected_charts=expected_charts,
                max_chart_aspect_error=aspect_error,max_chart_width_error_mm=width_error,passed=passed)
if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('pdf',type=Path);a=p.parse_args()
    result=measure(a.pdf);print(json.dumps(result,ensure_ascii=False));raise SystemExit(0 if result['passed'] else 1)
