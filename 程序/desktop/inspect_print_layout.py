"""读取桌面导出的印刷 HTML 和真实 PDF ，核对页边、拍位、指型图和已保存的音乐。"""
from pathlib import Path as P
import re,json,sys,hashlib,datetime,subprocess
from collections import Counter
from xml.etree import ElementTree as ET
from playwright.sync_api import sync_playwright
ROOT=P(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'tools'))
from platform_runtime import CHROME
ROWS="""() => [...document.querySelectorAll('article.sheet .staffrow,section.sheet .music-row')].map(row=>{
 const page=row.closest('.sheet'),box=page.getBoundingClientRect();
 const x=e=>e.getBoundingClientRect().left-box.left,top=e=>e.getBoundingClientRect().top-box.top;
 const main=[...row.querySelectorAll('[data-tab-barline],[data-barline=tab]')],xs=main.map(x);
 const voice=[...row.querySelectorAll('.singing-pass > line,[data-barline=vocal]')];
 const gaps=voice.map(e=>Math.min(...xs.map(xx=>Math.abs(xx-x(e)))));
 const charts=[...row.querySelectorAll('g.grip,[data-inline-chart=true]')];
 const tops=charts.map(c=>top(c.querySelector('.string-line')||c.querySelector('line')));
 const overflow=[...row.querySelectorAll('text')].filter(e=>{const b=e.getBoundingClientRect();return b.width && (b.left<box.left-.25||b.right>box.right+.25||b.bottom>box.bottom+.25||b.top<box.top-.25)});
 const b=row.getBoundingClientRect(),footer=page.querySelector('footer').getBoundingClientRect();
 const controls=[...row.querySelectorAll('.navigation .volta-start text,.navigation [data-jump] text,[data-print-marker] text')];
 const collision=(a,b)=>Math.min(a.right,b.right)-Math.max(a.left,b.left)>.75&&Math.min(a.bottom,b.bottom)-Math.max(a.top,b.top)>.75;
 const marks=charts.map(e=>e.getBoundingClientRect());const jumps=controls.filter(e=>marks.some(m=>collision(m,e.getBoundingClientRect())));
 const beats=[...row.querySelectorAll('[data-tab]')].map(t=>{const s=t.closest('svg');const [num,tick]=t.dataset.tab.split('/');const bar=s.querySelector('[data-tab-barline="'+num+'"]');return Math.abs(+t.getAttribute('x')-+bar.dataset.beatOrigin-(JSON.parse(bar.dataset.columns)[tick]??+tick*+s.dataset.tickScale));});
 const spread=q=>q.length?Math.max(...q)-Math.min(...q):0;
 return {page:[...document.querySelectorAll('.sheet')].indexOf(page)+1,left:Math.min(...xs),right:Math.max(...xs),vocal_edge:Math.max(0,...gaps),chord_step:spread(tops),charts:charts.length,beat:Math.max(0,...beats),overflow:overflow.length,nav_contacts:jumps.map(e=>e.textContent),top:b.top-box.top,bottom:b.bottom-box.top,footer_gap:footer.top-b.bottom,markers:[...row.querySelectorAll('[data-block]')].map(e=>+e.dataset.block),bar_ids:[...row.querySelectorAll('[data-plays],[data-print-measure]')].map(e=>e.dataset.plays||e.dataset.printMeasure)};
})"""
VOCAL="""()=>[...document.querySelectorAll('.music-row svg')].map(s=>{
 const b=s.closest('.sheet').getBoundingClientRect(),edges=[...s.querySelectorAll('[data-barline=vocal]')].map(e=>e.getBoundingClientRect().left-b.left);
 return {left:Math.min(...edges),right:Math.max(...edges),count:edges.length-1};
}).filter(r=>r.count>0)"""
def spread(rows,key):return max(r[key] for r in rows)-min(r[key] for r in rows)
def ending_issues(files):
    plan=json.loads((files.parent/'prepared_guitar/guitar/repeat_plan.json').read_bytes())
    ends=[('volta_'+str(i),*g[key]) for g in plan.get('repeat_groups',[])
          for i,key in [(1,'first_ending'),(2,'second_ending')] if g.get(key)]
    if not ends:
        return []
    issues=[]
    for path in (files/'吉他伴奏谱/evidence').glob('row_*.svg'):
        root=ET.parse(path).getroot()
        numbers={int(e.get('data-print-measure')) for e in root.iter() if e.get('data-print-measure')}
        brackets=[e for e in root.iter() if e.get('data-volta-kind')]
        for kind,first,last in ends:
            if not any(first<=n<=last for n in numbers):continue
            matching=[e for e in brackets if e.get('data-volta-kind')==kind and
                      first<=int(e.get('data-first'))<=int(e.get('data-last'))<=last]
            if len(matching)!=1:
                issues.append(f'{path.stem} 同一个房子印有 {len(matching)} 段顶线')
    return issues


def inspect(files,browser):
    v=json.loads((files/'吉他伴奏谱/verification.json').read_bytes());x=json.loads((files/'desktop_export.json').read_bytes())
    tab=next(f for f in (files/'吉他伴奏谱').glob('*.html') if f.name!='index.html')
    p=browser.new_page();p.emulate_media(media='print')
    def open_doc(f):p.goto(f.resolve().as_uri());p.evaluate('document.fonts.ready')
    open_doc(tab);rows=p.evaluate(ROWS)
    open_doc(files/'简谱/简谱_打印预览.html');voice=p.evaluate(VOCAL);p.close()
    assert len(rows)==v['rows'] and rows and voice
    bounds={k:round(spread(rows,k),3) for k in ('left','right')}
    bounds.update(vocal_left=round(spread(voice,'left'),3),vocal_right=round(spread(voice,'right'),3))
    issues=ending_issues(files)
    for k,val in bounds.items():
        if val>1:issues.append(f'{k} 相差 {val:.2f} CSS 像素')
    for k,tol in [('vocal_edge',.4),('chord_step',.45),('beat',.04),('overflow',0)]:
        hits=[(n+1,round(r[k],3)) for n,r in enumerate(rows) if r[k]>tol]
        if hits:issues.append(f'{k} '+str(hits[:8]))
    nav=[(i+1,r['nav_contacts']) for i,r in enumerate(rows) if r['nav_contacts']]
    if nav:issues.append('房号与指型图相交 '+str(nav))
    return dict(pages=v['pages'],vocal_pages=x['vocal']['pages'],layout=v['layout_id'],counts=list(Counter(r['page'] for r in rows).values()),bars=v['bars_per_row'],source=x['source_sha256'],bounds=bounds,issues=issues,rows=rows,vocal_bars=voice,route=v.get('route_expanded_from_paper'),signs=v.get('printed_signs'),original_voice=v.get('original_voice'),source_picking=v.get('tab_notes_expanded'))
def main():
 dest=P(sys.argv[1]);work=P(sys.argv[2]);res={}
 with sync_playwright() as pl:
    browser=pl.chromium.launch(executable_path=CHROME,headless=True)
    for f in sorted(work.glob('*/files/desktop_export.json')):
        name=f.parents[1].name
        try:res[name]=inspect(f.parent,browser);print(name,res[name]['issues'],flush=True)
        except Exception as error:res[name]={'issues':[str(error)]};print(name,error,flush=True)
    browser.close()
 dest.write_text(json.dumps(res,ensure_ascii=False,indent=1)+'\n')
 if not res or any(item['issues'] for item in res.values()):raise SystemExit(1)
if __name__=='__main__':main()
