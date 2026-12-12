"""Align the vocal baselines using actual printed glyph extents."""
from xml.etree import ElementTree as ET
from playwright.sync_api import sync_playwright
from platform_runtime import CHROME
from .vertical_profile import FIRST_VOICE_MM, VOICE_STEP_MM, PX_PER_MM, system_height_mm

MEASURE = """(svg, opt) => {
 const scale=svg.getBoundingClientRect().width/svg.viewBox.baseVal.width;
 const base=svg.getBoundingClientRect();
 const rect=e=>{const r=e.getBoundingClientRect(), half=(+e.getAttribute('stroke-width')||0)/2;
   return {l:(r.left-base.left)/scale-half,r:(r.right-base.left)/scale+half,
           t:(r.top-base.top)/scale-half,b:(r.bottom-base.top)/scale+half}};
 const tags='text,path,line,circle,ellipse,polygon,polyline,rect';
 const marks=e=>[...e.querySelectorAll(tags)].filter(k=>k.getAttribute('fill')!=='white').map(rect);
 const tabs=[...svg.querySelectorAll('[data-shared-tab]')].filter(t=>!t.closest('[data-variant-source-measure]'));
 const floor=Math.max(...tabs.flatMap(t=>[...t.querySelectorAll('.tab-string-line')].map(l=>rect(l).b)));
 let prev= floor, occupied=tabs.flatMap(marks);
 const passes=new Map();
 for(const g of svg.querySelectorAll('svg[data-vocal-pass]')){
    let n=Number(g.dataset.vocalPass);if(!passes.has(n))passes.set(n,[]);
    passes.get(n).push(g);
 }
 const shifts=[];
 for(const [n,groups] of [...passes].sort((a,b)=>a[0]-b[0])){
   const ref=groups[0];
   const centre=+ref.getAttribute('y')+118-ref.viewBox.baseVal.y;
   const ink=groups.flatMap(marks);
   ink.push(...[...svg.querySelectorAll('[data-pass-label="'+n+'"]')].map(rect));
   let shift=prev+(n===1?opt.first:opt.step)-centre;
   for(const a of ink)for(const b of occupied){
     if(a.r+1>b.l&&b.r+1>a.l)shift=Math.max(shift,b.b+opt.clear-a.t);
   }
   shifts.push(shift);
   occupied=ink.map(p=>({...p,t:p.t+shift,b:p.b+shift}));
   prev=centre+shift;
 }
 return {shifts,bottom:Math.max(...occupied.map(b=>b.b))+opt.clear};
}"""

def arrange(rows, spans, scales, units, charts, width, make_row):
    fragments=[]
    for (root,height,_),scale in zip(rows,scales):
        root.set('style',f'display:block;width:{width}px;height:{height*scale}px')
        fragments.append(ET.tostring(root,encoding='unicode'))
    with sync_playwright() as p:
        browser=p.chromium.launch(executable_path=CHROME,headless=True)
        page=browser.new_page()
        page.set_content('<meta charset="utf-8"><style>body{margin:0;font-family:"Microsoft YaHei",sans-serif}</style>'+''.join(fragments))
        page.evaluate('document.fonts.ready')
        roots=page.locator('body > svg').element_handles()
        if len(roots)!=len(rows):raise ValueError('无法测量全部吉他谱行')
        for i,(el,(a,b),scale) in enumerate(zip(roots,spans,scales)):
            per_mm=PX_PER_MM/scale
            measured=el.evaluate(MEASURE,dict(first=FIRST_VOICE_MM*per_mm,step=VOICE_STEP_MM*per_mm,clear=.8*per_mm))
            group=units[a:b]
            group[0]['vertical_positions']=measured
            root,h,detail=make_row(group,charts,width/scale)
            minimum=system_height_mm(len(measured['shifts']))*per_mm
            height=max(h,minimum)
            root.set('data-empty-tail',str(height-h))
            box=root.get('viewBox').split()
            root.set('viewBox',' '.join([*box[:3],str(height)]))
            rows[i]=(root,height,detail)
        browser.close()
