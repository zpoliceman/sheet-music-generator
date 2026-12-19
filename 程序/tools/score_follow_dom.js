// Read final print coordinates without attaching or moving any nodes.
(part) => [...document.querySelectorAll('.sheet')].map(sheet => {
    const paper = sheet.getBoundingClientRect()
    const all = (e,s) => [...e.querySelectorAll(s)]
    const X = x => (x-paper.left)/paper.width
    const Y = y => (y-paper.top)/(paper.height+(sheet.querySelector('.score-staff') ? .2*96/25.4 : 0))
    function box(e) {
        const r=e.getBoundingClientRect()
        return [X(r.left), Y(r.top), X(r.right), Y(r.bottom)]
    }
    function hit(e,t,kind) {
        const [a,y,b,z]=box(e)
        const x=e.hasAttribute('x') ? X(new DOMPoint(+e.getAttribute('x'),0).matrixTransform(e.getScreenCTM()).x) : (a+b)/2
        return [t,x,y,z,kind]
    }
    function voice(e) {
        const glyphs=all(e,'.vocal-time-glyph')
        const hits=glyphs.map(g=>hit(g.querySelector('text'),+g.dataset.startTick,
            g.dataset.grace==='true'?'grace':'vocal'))
        // One pass over the text nodes keeps a labelled, in-band word unique.
        for(const el of all(e,'text')) {
            const y=+el.getAttribute('y')
            if(!el.textContent.trim() || !(el.matches('[data-lyric],[data-lyric-column]') ||
                (158<=y && y<=190))) continue
            const h=hit(el,0,'lyric')
            const col=el.dataset.lyricColumn
            const owner=glyphs.find(g=>col && g.querySelector('text').dataset.figureColumn===col)
            const near=hits.filter(v=>v[4]==='vocal').sort((a,b)=>Math.abs(a[1]-h[1])-Math.abs(b[1]-h[1]))[0]
            if(owner || near) hits.push([owner ? +owner.dataset.startTick : near[0],...h.slice(1)])
        }
        const rect=box(e)
        if(hits.length) {
            rect[1]=Math.min(...hits.map(h=>h[2]),...(e.matches('.native-voice')?[rect[1]]:[]))
            rect[3]=Math.max(...hits.map(h=>h[3]),...(e.matches('.native-voice')?[rect[3]]:[]))
        }
        return {play:+(e.dataset.sourceBar||e.dataset.sourceMeasure),pass:+e.dataset.vocalPass||null,rect,hits}
    }
    function tab(e) {
        const lines=all(e,'.tab-string-line').map(box)
        const hits=all(e,'[data-rhythm-tick]').map(l=>hit(l,+l.dataset.rhythmTick,'stem'))
        for(const n of all(e,'g[data-note-id]')) {
            const t=n.querySelector('text')
            if(t) hits.push(hit(t,+n.dataset.startTick,'tab'))
        }
        return {rect:[...lines[0].slice(0,2),...lines.at(-1).slice(2)],hits}
    }
    const rows=all(sheet,'.music-row > svg, svg.score-staff')
    const systems=[]
    for(const row of rows) {
        const bbox=box(row)
        let bars
        if(part==='vocal') {
            const edges=all(row,'[data-barline="vocal"]').map(box)
            bars=all(row,'[data-follow-bar]').map((g,i)=>{
                const d=g.dataset, n=+d.followBar
                const hits=all(g,'[data-follow-tick]').map(e=>hit(e,+e.dataset.followTick,e.dataset.followKind))
                return {number:n,plays:[n],start:+d.start,end:+d.end,
                    rect:[...edges[i].slice(0,2),...edges[i+1].slice(2)],hits}
            })
        } else if(row.matches('.score-staff')) {
            const edges=all(row,'[data-tab-barline]').map(box)
            bars=all(row,'[data-plays]').map((e,i)=>{
                const number=+(e.dataset.bar||e.dataset.altBar),plays=e.dataset.plays.split(',').map(Number)
                const rect=[...edges[i].slice(0,2),...edges[i+1].slice(2)]
                const voices=all(row,'.native-voice').filter(v=>+v.dataset.printBar===number).map(voice)
                const hits=all(row,'[data-rhythm-tick]').map(l=>hit(l,+l.dataset.rhythmTick,'stem'))
                    .filter(h=>h[1]>=rect[0] && h[1]<rect[2])
                for(const t of all(row,'text[data-tab]')) {
                    const [bar,at]=t.dataset.tab.split('/').map(Number)
                    if(bar===number) hits.push(hit(t,at,'fret'))
                }
                const printed=e.textContent.trim().split(/\s/)[0].split('/')
                return {number,plays,rect,voices,hits,printed}
            })
        } else {
            bars=all(row,'[data-print-measure]').map(g=>{
                const voices=all(g,'svg[data-vocal-pass]').map(voice)
                const variants=all(g,'[data-variant-source-measure]').map(v=>({
                    play:+v.dataset.variantSourceMeasure,pass:+v.dataset.variantPass,...tab(v.querySelector('[data-shared-tab]'))}))
                const printed=g.querySelector('[data-measure-label]')?.textContent.split('　')[0].split(/[,/]/).map(s=>s.trim())
                return {number:+g.dataset.printMeasure,plays:voices.map(v=>v.play),voices,variants,printed,
                        ...tab(g.querySelector('[data-shared-tab]'))}
            })
        }
        if(!bars.length) throw Error('无法识别谱行')
        const grid=row.closest('.staffrow')
        if(grid && systems.at(-1)?.grid===grid) {
            systems.at(-1).bars.push(...bars)
        } else systems.push({grid,bbox:grid?box(grid):bbox,bars})
    }
    return systems.map(({bbox,bars})=>({bbox,bars}))
})
