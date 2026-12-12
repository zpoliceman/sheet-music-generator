"""Physical dimensions measured on the accepted portrait reference score."""
SIDE_MM = 6.
TOP_MM = 5.
BOTTOM_MM = 4.
SYSTEM_GAP_MM = 3.
FIRST_VOICE_MM = 7.
VOICE_STEP_MM = 16.
GUITAR_BLOCK_MM = 33.
PX_PER_MM = 96 / 25.4

def system_height_mm(passes):
    return GUITAR_BLOCK_MM + passes * VOICE_STEP_MM

# Reference renderer uses 550 drawing units across 194 mm; the other SVG is
# printed at half a CSS pixel per unit. All sizes below derive from this ruler.
REFERENCE_WIDTH = 550.
REFERENCE_MM = 194.
SVG_PRINT_SCALE = .5
REFERENCE_TO_SVG = REFERENCE_MM / REFERENCE_WIDTH * PX_PER_MM / SVG_PRINT_SCALE
STRING_STEP = 6.
VOICE_SCALE = .375
NUMERAL_FONT = 28.
NORMAL_LYRIC_PT = 9.75
LYRIC_FONT = NORMAL_LYRIC_PT / (VOICE_SCALE*REFERENCE_MM/REFERENCE_WIDTH*72/25.4)
FRET_FONT = 7.4
LABEL_FONT = 6.
GRID_WIDTH = 25.
GRID_HEIGHT = 19.
INK='#192321'
from html import escape

def txt(x,y,value,size=8.8,anchor='middle',bold=False,attrs=''):
    return (f'<text x="{x:.2f}" y="{y:.2f}" font-size="{size}" text-anchor="{anchor}" '
            f'font-weight="{700 if bold else 400}" {attrs}>{escape(str(value))}</text>')


def line(x,y,x2,y2,width=.45,attrs=''):
    return f'<line x1="{x:.2f}" y1="{y:.2f}" x2="{x2:.2f}" y2="{y2:.2f}" stroke="{INK}" stroke-width="{width}" {attrs}/>'


def diagram(grip,center,y,bar,at,caption):
    from approved_guitar_grips import diagram_start_fret, require_printed
    frets={int(s):f for s,f in grip['frets'].items()}
    row=require_printed(grip['name'], ((s, frets.get(s, -1)) for s in range(6, 0, -1)), f'印刷小节 {bar}，拍位 {at}')
    pos=diagram_start_fret(frets)
    cells=max(4,max(frets.values())-pos+1)
    el=[txt(17.5,7,grip['name'],8.5,bold=True,attrs='class="chord" data-chord-label="true"')]
    if caption:
        el.append(txt(17.5,-1,caption,6.4,attrs='class="visits"'))
    for s in range(1,7):
        x=5+(6-s)*GRID_WIDTH/5
        el.append(line(x,15,x,15+GRID_HEIGHT,.45,'class="string-line"'))
        f=frets.get(s,-1)
        if f<=0:el.append(txt(x,13.8,'○' if f==0 else '×',5.5,attrs=f'class="string-status" data-string="{s}"'))
        else:
            dot_y=15+(f-pos+.5)*GRID_HEIGHT/cells;el.append(f'<circle cx="{x}" cy="{dot_y:.2f}" r="1.8" class="pressed-string" data-string="{s}"/>')
    for f in range(cells+1):
        width=1.2 if f==0 and pos==1 else .55
        el.append(line(5,15+GRID_HEIGHT*f/cells,5+GRID_WIDTH,15+GRID_HEIGHT*f/cells,width,'class="fret-line"'))
    barre=row['横按'] if row is not None else grip.get('barre')
    if barre:
        low,high,fret=barre
        bar_y=15+(fret-pos+.5)*GRID_HEIGHT/cells
        el.append(line(5+(6-low)*5,bar_y,5+(6-high)*5,bar_y,2.6,'class="barre" stroke-linecap="round"'))
    if pos>1:el.append(txt(32,19,str(pos),6,'start',attrs='class="position" data-start-fret="true"'))
    return (f'<g class="grip" data-grip="{bar}/{at}" transform="translate({center-17.5:.2f} {y:.2f})" '
            f'aria-label="{escape(grip["name"])}">'+''.join(el)+'</g>')



MINIMUM_SYSTEM_GAP_MM = 1.
EXTRA_ROW_THRESHOLD = .5

def paginate(heights,first_capacity,body_capacity,removable=None):
    """All distances are CSS pixels at physical print size."""
    normal=SYSTEM_GAP_MM*PX_PER_MM
    floor=MINIMUM_SYSTEM_GAP_MM*PX_PER_MM
    def pack(allow_trim):
        pages=[]
        start=0
        while start<len(heights):
            capacity=first_capacity if start==0 else body_capacity
            total=0.
            blank=0.
            chosen=None
            for end in range(start,len(heights)):
                count=end-start+1
                height=heights[end]
                free=capacity-total-max(0,count-2)*normal
                total+=height
                if allow_trim:
                    blank+=removable[end]
                gap=normal
                trim=0.
                if total+(count-1)*normal>capacity:
                    if count==1 or free<EXTRA_ROW_THRESHOLD*height:
                        break
                    gap=(capacity-total)/(count-1)
                    if gap<floor:
                        need=total+(count-1)*floor-capacity
                        if need>blank or blank<=0:
                            break
                        gap=floor
                        trim=need/blank
                chosen=(count,gap,trim)
            if chosen is None:
                raise ValueError('谱行高度超出纸面正文')
            pages.append(chosen)
            start+=chosen[0]
        return pages

    # Fill each page in reading order. Keep complete system heights when
    # reclaiming measured blank inside systems would save no sheet of paper.
    whole=pack(False)
    if removable and any(removable) and len(whole)>1:
        compact=pack(True)
        if len(compact)<len(whole):
            return compact
    return whole


PLACE_LABELS = """() => {
 const px=96/25.4;
 const box=e=>e.getBoundingClientRect();
 const defaultOffsets=[-.6,-1,-1.6,-2.2,-2.8,-3.4,-4,-4.6,-5.2];
 // Keep established positions first. Narrow gaps between a diagram and string 1
 // can fit the label between two of the original baseline heights.
 const intermediateOffsets=Array.from({length:47},(_,i)=>-(6+i)/10)
   .filter(offset=>!defaultOffsets.includes(offset));
 // If the tab and a chord diagram fill the usual lane, try higher baselines.
 // Keep the same row-boundary and ink-clearance checks for every position.
 const higherOffsets=Array.from({length:220},(_,i)=>-(53+i)/10);
 const offsets=defaultOffsets.concat(intermediateOffsets,higherOffsets);
 for(const row of document.querySelectorAll('.score-staff,.music-row>svg')){
   const bars=[...row.querySelectorAll('[data-bar],[data-alt-bar],[data-measure-label]')];
   const obstacles=[...row.querySelectorAll('.grip,[data-inline-chart],.navigation text,[data-volta-kind] line,[data-volta-kind] text,[data-print-marker] path,[data-print-marker] circle,[data-print-marker] text,[data-tab],[data-note-id] text,[data-shared-tab] circle,[data-technique-id]')].map(box);
   let precedingInk;
   for(let j=0;j<bars.length;j++){
     const label=bars[j],ctm=label.getScreenCTM(),x=+(label.dataset.originX??label.getAttribute('x')),y=+(label.dataset.originY??label.getAttribute('y'));
     label.dataset.originX=x;label.dataset.originY=y;
     const origin=new DOMPoint(x,y).matrixTransform(ctm);
     const right=j+1<bars.length?new DOMPoint(+(bars[j+1].dataset.originX??bars[j+1].getAttribute('x')),0).matrixTransform(bars[j+1].getScreenCTM()).x:box(row).right;
     let ok=false;
     for(const dy of offsets){
       for(let shift=0;shift<=Math.min(16,(right-origin.x)/px*.5)+.01;shift+=.4){
         label.setAttribute('x',x+shift*px/ctm.a);label.setAttribute('y',y+dy*px/ctm.d);
         const b=box(label);
         const viewport=box(row);
         if(b.top<viewport.top){
           const unit=row.closest('.music-row,.unit'), sheet=row.closest('.sheet');
           if(!sheet || b.top<box(sheet).top+px)continue;
           if(!precedingInk){
             const previous=unit?.previousElementSibling || sheet.querySelector('header');
             precedingInk=previous ? [...previous.querySelectorAll('svg text,svg line,svg circle,svg path,svg rect,svg polygon,svg polyline,h1,.artist,.meta,span')].map(box) : [];
           }
           if(precedingInk.some(a=>a.right+px>b.left&&b.right+px>a.left&&a.bottom+px>b.top&&b.bottom+px>a.top))continue;
         }
         if(b.right>right-.1 || obstacles.some(a=>a.right+.5>b.left&&b.right+.5>a.left&&a.bottom+.5>b.top&&b.bottom+.5>a.top))continue;
         if(b.top<viewport.top)row.style.overflow='visible';
         ok=true;break;
       }
       if(ok)break;
     }
     if(!ok)throw Error('小节号在六线谱左上角缺少净空：'+label.textContent);
     obstacles.push(box(label));
   }
 }
}"""
