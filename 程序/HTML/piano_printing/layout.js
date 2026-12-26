// Coordinates in each system are millimetres. Only the music glyphs use Verovio units.
const NS = 'http://www.w3.org/2000/svg'
const family = '"Noto Sans CJK SC", "DejaVu Sans", sans-serif'
const latin = '"DejaVu Sans", "Noto Sans CJK SC", sans-serif'
const english = '"Liberation Sans", "DejaVu Sans", sans-serif'
const Y = [8.9, 42.8, 62.1]
const H = 6.45
const W = 184
const make = (parent, name, attrs = {}, text = null) => {
    const obj = document.createElementNS(NS, name)
    for (const [key, value] of Object.entries(attrs)) obj.setAttribute(key, value)
    if (text !== null) obj.textContent = text
    parent.append(obj)
    return obj
}
function stroke(g, x1, y1, x2, y2, width=.18) {
    return make(g, 'line', {x1, y1, x2, y2, stroke:'#12191d', 'stroke-width':width})
}
function clamp(x,a,b) {return Math.max(a, Math.min(b, x))}
function pathValues(path) {return path.getAttribute('d').match(/-?[\d.]+/g).map(Number)}
function mid(r) {return (r.l+r.r)/2}
function overlap(a,b,g=.1) {return a.l<b.r+g && a.r+g>b.l && a.t<b.b+g && a.b+g>b.t}
function label(g, text, x, y, pt, role, font=family, weight=400, anchor='middle') {
    return make(g,'text', {class:role,x,y,'font-size':pt*25.4/72,'font-family':font,
                            'font-weight':weight,'text-anchor':anchor}, text)
}
function rect(o, row) {
    const r=o.getBoundingClientRect(), s=W/row.width
    return {l:(r.left-row.left)*s, r:(r.right-row.left)*s, t:(r.top-row.top)*s, b:(r.bottom-row.top)*s}
}
function place(g, raw, measures, bars, stats, curves) {
    const top=Y, sy=H/720
    const original=[...measures[0].querySelectorAll(':scope > .staff')]
        .map(el => pathValues(el.querySelector(':scope > path'))[1])
    if(original.length!==3) throw Error('三谱表数量异常')
    const x0=pathValues(measures[0].querySelector('.staff > path'))[0]
    const x1=pathValues(measures.at(-1).querySelector('.staff > path'))[2]
    const sx=(W-4.5)/(x1-x0)
    stats.maxAspect=Math.max(stats.maxAspect||1,sx/sy)
    if(sx/sy>1.12) throw Error('行尾音符横向拉伸 '+bars[0].number)
    const xAt=x=>3.75+sx*(x-x0)
    function put(obj,k) {
        const container=make(g,'g',{class:'ink','data-staff':k,transform:'matrix('+[sx,0,0,sy,xAt(0),top[k]-sy*original[k]].join(' ')+')'})
        container.append(obj)
    }
    // Reuse the engraved brace with the transformed distance between the piano staves.
    const brace=raw.querySelector('.grpSym')
    if(brace) {
        const height=(top[2]+H-top[1])/(original[2]+720-original[1])
        const container=make(g,'g',{class:'ink',transform:'matrix('+[.009,0,0,height,3.75-.009*x0,top[1]-height*original[1]].join(' ')+')'})
        container.append(brace)
    }
    stroke(g,3.86,top[0],3.86,top[2]+H,.22)
    for(const ctl of raw.querySelectorAll('.tie,.slur')) {
        const p=ctl.querySelector('path')
        if(!p) continue
        const y=pathValues(p)[1]
        const distances=original.map(t=>Math.abs(y-t-360))
        const id=ctl.id || [...ctl.classList].find(s=>s.startsWith('id-'))?.slice(3)
        put(ctl,curves[id]??(ctl.classList.contains('slur')?0:distances.indexOf(Math.min(...distances))))
    }
    for(const [i,m] of measures.entries()) {
        const bar=bars[i]
        const staves=[...m.querySelectorAll(':scope > .staff')]
        if(staves.length!==3) throw Error('缺谱表 '+bar.number)
        bar.edges=[]
        for(const [k,st] of staves.entries()) {
            const lines=st.querySelectorAll(':scope > path')
            const [a,y,b]=pathValues(lines[0])
            if(lines.length<5 || y!==original[k]) throw Error('五线不齐 '+bar.number)
            bar.edges.push([xAt(a),xAt(b)])
            for(const o of st.querySelectorAll('.verse,.syl,.fing,.label,.labelAbbr')) o.remove()
            put(st,k)
        }
        const [a,b]=bar.edges[0]
        bar.l=i?bars[i-1].r:a
        bar.r=b
        const end=m.querySelector(':scope > .barLine')
        if(end) {
            const xs=new Map()
            for(const p of end.querySelectorAll('path')) {
                const [x]=pathValues(p)
                xs.set(xAt(x),Number(p.getAttribute('stroke-width')||27)*sx)
            }
            // A courtesy meter or a harmony offset can extend the staff beyond
            // its own bar line. Timing must end at the printed bar line.
            if(xs.size) bar.r=Math.min(...xs.keys())
            for(const [x,w] of xs) {
                const v=stroke(g,x,top[0],x,top[0]+H,w)
                const p=stroke(g,x,top[1],x,top[2]+H,w)
                v.setAttribute('class','vbar')
                p.setAttribute('class','pbar')
            }
        }
    }
    // All text in the final PDF is typeset by Chrome with explicit platform fonts.
    for(const el of g.querySelectorAll('.ink text')) el.remove()
}

function pack(items,lo,hi,gap,stats) {
    // Fit centres to the measured widths by least squares with non-overlap constraints.
    if(!items.length) return
    let total=0
    for(const item of items) {
        item.width=item.el.getComputedTextLength()
        total+=item.width
    }
    let factor=Math.min(1,(hi-lo-(items.length-1)*gap)/Math.max(total,.01))
    // Bound drift even in short dense phrases surrounded by long rests.
    if (!items[0].n || items.some(i=>i.n.lyric.text.length>1)) {
        for(let i=0;i<items.length;i++) {
            let sum=0
            for(let j=i;j<items.length;j++) {
                sum+=items[j].width
                const width=sum-.5*(items[i].width+items[j].width)
                if(width>.1) factor=Math.min(factor,Math.max(.72,
                    (items[j].x-items[i].x+5-gap*(j-i))/width))
            }
        }
    }
    stats.minWidthScale=Math.min(stats.minWidthScale,factor)
    let used=0
    const pools=[]
    for(const [i,item] of items.entries()) {
        item.width*=factor
        if(factor<.9999) {
            item.el.setAttribute('textLength',item.width)
            item.el.setAttribute('lengthAdjust','spacingAndGlyphs')
        }
        item.base=used+item.width/2
        used+=item.width+gap
        pools.push({start:i,end:i,w:1,x:item.x-item.base})
        while(pools.length>1 && pools.at(-1).x<pools.at(-2).x) {
            const b=pools.pop(),a=pools.at(-1)
            a.end=b.end
            a.x=(a.x*a.w+b.x*b.w)/(a.w+b.w)
            a.w+=b.w
        }
    }
    for(const p of pools) for(let i=p.start;i<=p.end;i++) {
        const item=items[i]
        item.cx=item.base+clamp(p.x,lo,hi-used+gap)
        item.el.setAttribute('x',item.cx)
        const shift=Math.abs(item.cx-item.x)
        if(shift>stats.maxShift) {
            stats.maxShift=shift
            stats.shifted=[item.el.textContent,item.x,item.cx,item.n?.id]
        }
    }
}
function annotate(g,bars,stats) {
    const row=g.getBoundingClientRect()
    const vocalInk=[...g.querySelectorAll('.ink[data-staff="0"]')]
    const low=Math.max(...vocalInk.map(o=>rect(o,row).b))
    const lift=clamp(low-23.4,0,3.2)
    if(lift>0) {
        for(const o of vocalInk) o.setAttribute('transform','translate(0,'+(-lift)+') '+o.getAttribute('transform'))
        for(const v of g.querySelectorAll('.vbar')) {
            for(const attr of ['y1','y2']) v.setAttribute(attr,Number(v.getAttribute(attr))-lift)
        }
        const start=g.querySelector(':scope > line')
        start.setAttribute('y1',Y[0]-lift)
    }
    const heads=new Map()
    for(const obj of g.querySelectorAll('.note')) {
        const head=obj.querySelector('.notehead use')
        if(!head || heads.has(obj.id)) throw Error('空音头或重复编号 '+obj.id)
        heads.set(obj.id,rect(head,row))
    }
    const objects=[]
    let voiceBottom=19.8
    for(const el of g.querySelectorAll('.notehead use,.stem path,.flag use,.accid use,.beam > polygon,.tie path,.slur path,.rest use,.mRest use,.clef use,.keyAccid use,.meterSig use,.ledgerLines path,.pbar,.vbar')) {
        const r=rect(el,row)
        if(el.closest('.ink')?.dataset.staff==='0' || r.t<21 || r.b<27) voiceBottom=Math.max(voiceBottom,r.b)
        objects.push({...r,role:el.parentElement.getAttribute('class')})
    }
    const lyricY=voiceBottom+4.75
    const chordY=Math.max(31.7,lyricY+5.9)
    const numbers=[], lyrics=[], chords=[], fingers=[], dynamics=[], sections=[], pedal=[], vocal=[]
    let pedalStart=bars[0].down?4:null
    let minL=0
    for(const [j,bar] of bars.entries()) {
        const anchors=new Map()
        for(const n of bar.notes) {
            const r=heads.get(n.id)
            if(!r) throw Error('音符未绘制 '+n.id)
            heads.delete(n.id)
            stats.count++
            n.x=mid(r)
            if(n.staff===1 && !n.grace) vocal.push(n)
            if(!n.grace && (!anchors.has(n.t) || n.staff===2)) anchors.set(n.t,n.x)
            if(n.finger) fingers.push(n)
            if(n.lyric?.text) {
                const ascii=/^[\x00-\x7f]+$/.test(n.lyric.text)
                const join=n.lyric.syllabic==='begin'||n.lyric.syllabic==='middle'
                const el=label(g,n.lyric.text+(join?'-':''),n.x,lyricY,ascii?9.6:10.4,'lyric',ascii?english:family)
                lyrics.push({x:n.x,el,n})
                stats.lyrics++
            }
        }
        const first=anchors.size ? Math.min(...anchors.values()):bar.l+3
        if(!j) minL=clamp(first-6,3.5,19)
        if(!anchors.has(bar.start)) anchors.set(bar.start,bar.l+(j?2:Math.min(19,(bar.r-bar.l)*.78)))
        anchors.set(bar.end,bar.r-.2)
        const times=[...anchors.keys()].sort((x,y)=>x-y)
        function at(t) {
            if(anchors.has(t)) return anchors.get(t)
            const k=times.findIndex(x=>x>t)
            if(k<=0) return bar.r
            const a=times[k-1],b=times[k]
            return anchors.get(a)+(t-a)/(b-a)*(anchors.get(b)-anchors.get(a))
        }
        if(!j) {
            const num=label(g,String(bar.number),.4,5.2,9,'number',latin,600,'start')
            numbers.push(num)
        }
        if(bar.section) sections.push({x:Math.max(j?bar.l+5:15,bar.l+5),text:bar.section})
        if(bar.dynamic) dynamics.push({x:first,text:bar.dynamic})
        for(const c of bar.cues) {
            const x=at(c.start_tick), previous=sections.at(-1), hint=c.label||'轻声'
            if(previous?.hint===hint && x-previous.x<8)
                previous.text=previous.text.split('（')[0]+c.text+'（'+hint+'）'
            else sections.push({x,text:c.text+'（'+hint+'）',hint})
        }
        for(const c of bar.chords) {
            const x=at(c.at)
            const el=label(g,c.text,x,chordY,10,'chordName',latin,600)
            el.setAttribute('data-mei',c.id)
            chords.push({x,el,bar})
            stats.chords++
        }
        for(const e of bar.pedals) {
            const x=at(e.tick)
            if(e.value>=64) pedalStart=x
            else if(pedalStart!==null) {pedal.push([pedalStart,x]);pedalStart=null}
        }
    }
    if(heads.size) throw Error('出现额外音符 '+Array.from(heads.keys())[0])
    if(pedalStart!==null) pedal.push([pedalStart,W-.8])
    pack(lyrics,minL,W-.2,.58,stats)
    pack(chords,.35,W-.3,1.2,stats)
    for(const c of chords) {
        c.cx=clamp(c.cx,c.bar.l+.25,c.bar.r-.35)
        c.el.setAttribute('x',c.cx)
        if(Math.abs(c.cx-c.x)>2.5) stats.warnings.push([c.bar.number,'和弦横移',c.el.textContent,c.x,c.cx])
    }
    for(const [i,item] of lyrics.entries()) {
        const next=lyrics[i+1], n=item.n
        const x=item.cx+item.width/2+.32
        let right=next?next.cx-next.width/2-.32:W-.6
        const y=lyricY+.27
        if(n.lyric.extend==='start') {
            const stop=vocal.slice(vocal.indexOf(n)+1).find(z=>z.lyric?.extend==='stop' || z.lyric?.text)
            if(stop && !stop.lyric.text) right=Math.min(right,stop.x+1.1)
            if(right-x>1.2) stroke(g,x,y,right,y,.12)
        }
    }
    // Place each mark against the actual vector outlines, in order of fixed and flexible labels.
    const occupied=objects.slice()
    function reserve(el, offsets, avoid=true) {
        const r=rect(el,row)
        for(const [dx,dy] of offsets) {
            const candidate={l:r.l+dx,r:r.r+dx,t:r.t+dy,b:r.b+dy,role:el.getAttribute('class')}
            if(candidate.l<-.05 || candidate.r>W+.05 || candidate.t<-.5 || candidate.b>81) continue
            if(avoid && occupied.some(o=>overlap(o,candidate,.18))) continue
            if(dx || dy) el.setAttribute('transform','translate('+dx+' '+dy+')')
            occupied.push(candidate)
            return
        }
        stats.warnings.push([bars[0].number,el.getAttribute('class'),el.textContent,r,
                             occupied.find(o=>overlap(o,r,.18))])
    }
    function* chordOffsets({el,bar}) {
        // Keep every existing vertical choice ahead of the spanning-tie fallbacks.
        yield* [0,.6,-.5,1.2,1.8,2.4,-1,-1.6,-2.2,3].map(y=>[0,y])
        for(const dy of [-2.8,-3.4,-4]) yield [0,dy]
        const r=rect(el,row)
        for(const dx of [1.2,2,2.8,3.6,-1.2,-2]) {
            // Keep the entire shifted name, including accidentals, inside its measure.
            if(r.l+dx<bar.l+.25 || r.r+dx>bar.r-.35) continue
            for(const dy of [0,-.6,-1.2,-1.8,-2.4,.6,1.2]) yield [dx,dy]
        }
    }
    for(const el of numbers) reserve(el,[0,-.6,-1.3,-2,-2.7].map(y=>[0,y]))
    for(const {el} of lyrics) reserve(el,[0,.5,1,1.5,2,-.4].map(y=>[0,y]))
    for(const chord of chords) reserve(chord.el,chordOffsets(chord))
    for(const s of sections) {
        const el=label(g,s.text,clamp(s.x,12,175),5.3,9.5,'section',family,700)
        reserve(el,[0,3,-3,6,-6,9,-9,12,-12,16,-16].flatMap(x=>[0,-.9,-1.65].map(y=>[x,y])))
    }
    for(const d of dynamics) {
        const el=label(g,d.text,d.x,57,11,'dynamic','"DejaVu Serif"',700)
        el.setAttribute('font-style','italic')
        reserve(el,[0,3,-3,6,-6,9,-9].flatMap(x=>[0,-1,1,-2,2].map(y=>[x,y])))
    }
    for(const n of fingers) {
        const isRight=n.staff===2
        const el=label(g,String(n.finger),n.x,isRight?40.8:73.1,8.3,'finger',latin)
        const shifts=isRight?[0,.3,.65,-.7,-1.4,-2.1,-2.8,-3.5,12.5,13.5,14.5,16,17.3,18.3]:[0,-.8,.8,-1.6,1.6,-13.8,-15,-16,-17.5,2.35,2.9,3.35]
        reserve(el,[0,-.8,.8,-1.5,1.5,-2.1,2.1,-2.7,2.7].flatMap(x=>shifts.map(y=>[x,y])))
        stats.fingers++
    }
    if(pedal.length) {
        const ped=label(g,'Ped.',.5,78.5,8.3,'pedal','"DejaVu Serif"',400,'start')
        ped.setAttribute('font-style','italic')
        reserve(ped,[[0,0],[0,1.4],[0,2.4]])
        for(let i=0;i<pedal.length;i++) {
            const a=Math.max(8.3,pedal[i][0]), b=Math.min(W-.3,pedal[i][1])
            if(b<a+.15) continue
            const y=78.5
            stroke(g,a,y,b,y,.17)
            stroke(g,a,y,a,y-1.05,.17)
            stroke(g,b,y,b,y-1.05,.17)
        }
    }
    return {count:bars.length, bars:bars.map(b=>b.number)}
}
function inspect(g,bars,stats) {
    const row=g.getBoundingClientRect()
    for(const el of g.querySelectorAll('.lyric')) {
        const points=parseFloat(getComputedStyle(el).fontSize)*el.getScreenCTM().d*72/96
        if(!Number.isFinite(points)||points<9) throw Error('歌词字号不足 '+points)
        stats.minLyricPt=Math.min(stats.minLyricPt??points,points)
    }
    const staves=[...g.querySelectorAll('.staff')]
    for(let i=0;i<staves.length;i+=3) {
        const group=staves.slice(i,i+3).map(s=>{
            const lines=s.querySelectorAll(':scope > path'), a=rect(lines[0],row),b=rect(lines[4],row)
            stats.minStaff=Math.min(stats.minStaff,b.t-a.t)
            return a
        })
        for(const k of ['l','r']) stats.barError=Math.max(stats.barError,
            Math.max(...group.map(e=>e[k]))-Math.min(...group.map(e=>e[k])))
    }
    const vp=[...g.querySelectorAll('.vbar')], pp=[...g.querySelectorAll('.pbar')]
    if(!vp.length || vp.length!==pp.length) throw Error('缺小节线')
    for(const [i,v] of vp.entries()) stats.barError=Math.max(stats.barError,
        Math.abs(mid(rect(v,row))-mid(rect(pp[i],row))))
    const marked=[...g.querySelectorAll('text')].map(o=>({...rect(o,row),role:o.getAttribute('class'),s:o.textContent}))
    // Re-read the transformed nodes, including the staff connectors, after all marks exist.
    const music=[...g.querySelectorAll('.ink use,.stem path,.beam polygon,.tie path,.slur path,.ledgerLines path,.pbar,.vbar')]
        .map(e=>({...rect(e,row),role:e.parentElement.getAttribute('class')}))
    for(const [i,r] of marked.entries()) {
        const other=music.find(o=>overlap(r,o,0))
        if(other) stats.warnings.push([bars[0].number,'标记与音符相交',r,other])
        for(const o of marked.slice(i+1)) if(overlap(r,o,0)) {
            stats.warnings.push([bars[0].number,'标记相交',r,o])
        }
    }
}
// Read ink after the vocal lift, lyric packing and chord collision checks.
function followRow(g,bars) {
    const paper=g.closest('.page').getBoundingClientRect()
    const X=x=>(x-paper.left)/paper.width, Y=y=>(y-paper.top)/paper.height
    const xAt=x=>X(new DOMPoint(x,0).matrixTransform(g.getScreenCTM()).x)
    const row=g.getBoundingClientRect()
    const staves=[...g.querySelectorAll('.staff')]
    const notes=new Map([...g.querySelectorAll('.note')].map(e=>[e.id,e.querySelector('.notehead use')]))
    const chords=new Map([...g.querySelectorAll('.chordName')].map(e=>[e.dataset.mei,e]))
    function hit(el,t,kind) {
        const r=el.getBoundingClientRect()
        return [t,X((r.left+r.right)/2),Y(r.top),Y(r.bottom),kind]
    }
    return {bbox:[X(row.left),Y(row.top),X(row.right),Y(row.bottom)],bars:bars.map((b,i)=>{
        const staves_y=staves.slice(3*i,3*i+3).map(s=>{
            const lines=s.querySelectorAll(':scope > path')
            return [Y(lines[0].getBoundingClientRect().top),Y(lines[4].getBoundingClientRect().bottom)]
        })
        const hits=b.notes.map(n=>hit(notes.get(n.id),n.t-b.start,
            n.grace?'grace':['vocal','right','left'][n.staff-1]))
        for(const c of b.chords) hits.push(hit(chords.get(String(c.id)),c.at-b.start,'chord'))
        return {number:b.number,plays:[b.number],start:b.start,end:b.end,staves_y,hits,
            rect:[xAt(b.l),staves_y[0][0],xAt(b.r),staves_y[2][1]]}
    })}
}
window.engrave=async data=>{
    await Promise.all(['400 10pt "Noto Sans CJK SC"','700 10pt "Noto Sans CJK SC"',
        '400 10pt "DejaVu Sans"','700 10pt "DejaVu Sans"','italic 10pt "DejaVu Serif"','400 10pt "Liberation Sans"']
        .map(s=>document.fonts.load(s,'钢琴歌词A♭♯♮')))
    await document.fonts.ready
    const stats={count:0,lyrics:0,chords:0,fingers:0,warnings:[],minStaff:100,barError:0,minWidthScale:1,maxShift:0,pages:[]}
    const [artist,...names]=data.song.split(' - ')
    const follow=[]
    for(const [p,page] of data.pages.entries()){
        const section=document.createElement('section')
        section.className='page'
        section.innerHTML='<header><div><b></b><small></small></div><span>钢琴弹唱谱</span></header><footer><span>人声 ＋ 钢琴</span><span></span></footer>'
        section.querySelector('b').textContent=names.join(' - ')||artist
        section.querySelector('small').textContent=names.length?artist:''
        section.querySelector('footer span:last-child').textContent=(p+1)+'  /  '+data.pages.length
        document.body.append(section)
        const raw=new DOMParser().parseFromString(page.svg,'image/svg+xml')
        const rows=raw.querySelectorAll('g.system')
        if(rows.length!==page.rows.length) throw Error('分页系统数 '+p+' '+rows.length)
        const result=[]
        for(const [i,bars] of page.rows.entries()) {
            const measures=[...rows[i].querySelectorAll('.measure')]
            if(measures.length!==bars.length) throw Error('行小节数 '+p+' '+i+' '+measures.length+' '+bars.length)
            const g=make(section,'svg',{class:'row',viewBox:'0 0 184 82',style:'top:'+(24+i*84.5)+'mm'})
            if(i===0) g.append(raw.querySelector('defs'))
            place(g,rows[i],measures,bars,stats,data.curves)
            result.push(annotate(g,bars,stats))
            inspect(g,bars,stats)
        }
        stats.pages.push({systems:result,expected:[...section.querySelectorAll('header,footer,svg.row text')]
                          .map(e=>e.textContent).join('')})
        follow.push([...section.querySelectorAll('svg.row')].map((g,i)=>followRow(g,page.rows[i])))
    }
    await document.fonts.ready
    window.followPiano=follow
    return stats
}
