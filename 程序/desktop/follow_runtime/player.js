(() => {
'use strict'
const $ = id => document.getElementById(id)
const {meta,parts,urls} = JSON.parse($('score-data').textContent)
const icons = {
  back:'M15 5l-7 7 7 7',next:'M9 5l7 7-7 7',down:'M6 9l6 6 6-6',
  file:'M5 2h9l5 5v15H5z M14 2v6h5 M9 12h6 M9 16h4',
  download:'M12 3v12m-5-5 5 5 5-5 M4 16v5h16v-5',
  panel:'M3 4h18v16H3z M9 4v16',fit:'M3 4v16 M21 4v16 M6 12h12 M9 9l-3 3 3 3 M15 9l3 3-3 3',
  full:'M9 4H4v5 M15 4h5v5 M4 15v5h5 M20 15v5h-5',
  help:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0 M9.5 9a2.6 2.6 0 1 1 4 2.3Q12 12 12 14 M12 17h.01',
  list:'M3 6h2 M3 12h2 M3 18h2 M9 6h12 M9 12h12 M9 18h12',
  pages:'M7 3h13v15H7z M3 7v15h13 M10 8h7 M10 12h7',
  prev:'M5 4v16 M19 5 8 12l11 7z',skip:'M19 4v16 M5 5l11 7-11 7z',
  play:'M7 4l13 8-13 8z',pause:'M6 5h4v14H6z M14 5h4v14h-4z',
  repeat:'M17 2l4 4-4 4 M21 6H7a4 4 0 0 0-4 4 M7 22l-4-4 4-4 M3 18h14a4 4 0 0 0 4-4',
  mix:'M3 6h4m4 0h10M3 12h11m4 0h3M3 18h3m4 0h11 M7 4h4v4H7z M14 10h4v4h-4z M6 16h4v4H6z',
  return:'M4 11a8 8 0 1 1 1 6 M4 4v7h7'
}
function icon(name){
  return '<svg viewBox="0 0 24 24" aria-hidden="true" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" stroke-width="1.8" fill="'+
    (['play','pause','prev','skip'].includes(name)?'currentColor':'none')+'"><path d="'+icons[name]+'"/></svg>'
}
for(const el of document.querySelectorAll('[data-i]')) el.innerHTML=icon(el.dataset.i)
function node(parent,tag,text){
  const el=document.createElement(tag)
  if(text!=null) el.textContent=text
  parent.append(el)
  return el
}
function active(el,on){
  el.classList.toggle('active',!!on)
  el.setAttribute('aria-pressed',String(!!on))
}
const clamp=(v,a,b)=>Math.max(a,Math.min(b,v))
const fmt=s=>[Math.floor(s/60),Math.floor(s%60)].map(v=>String(v).padStart(2,'0')).join(':')
const storage={
  load(){try{return JSON.parse(localStorage.getItem('smg-follow-v1'))||{}}catch{return {}}},
  save(){try{localStorage.setItem('smg-follow-v1',JSON.stringify({offsetMs,link:$('link').checked}))}catch{}}
}
const saved=storage.load()
let offsetMs=Number.isInteger(saved.offsetMs)&&Math.abs(saved.offsetMs)<=500&&saved.offsetMs%5===0?saved.offsetMs:0
$('link').checked=saved.link===true
$('title').textContent=meta.title
$('artist').textContent=meta.artist
$('meta').textContent=['1 = '+meta.key,'变调夹 '+meta.capo+' 品','♩ ≈ '+meta.bpm].join('   ·   ')
const clock=parts.guitar.clock, duration=clock.duration_seconds
const tracks=['guitar','piano','original','vocals','accompaniment']
const labels=['吉他','钢琴','原唱','单人声','原曲伴奏']
const audio=tracks.map(k=>{
  const a=new Audio()
  a.preload='auto'
  a.preservesPitch=true
  a.src=urls[k+'_audio']
  return a
})
const master=audio[0]
const presets={'纯吉他':[0],'吉他＋人声':[0,3],'纯钢琴':[1],'钢琴＋人声':[1,3],'原唱':[2],'单人声':[3],'原曲伴奏':[4]}
let state='loading',opSeq=0,intent=false,rate=1,preset='',fadeId=0
// A preset must not invalidate an in-flight seek, or vice versa.
let transportOp=0,mixOp=0
let pauses=0,seeks=0,loops=0,corrections=0,lastCheck=0,requested=null
let A=null,B=null,loop=false
let part='guitar',score=parts.guitar,current=null,viewPage=1,follow=true,single=false,zoom=100,fit=false
let sheets=[],pointer,tip,toastUntil=0,toast='',framePending=false
const stage=$('stage'),paper=$('paper'),choices=$('choices')
function outputGain(v){return Math.max(1e-8,v)}
function mix(values,immediate=false){
  const seq=mixOp=++opSeq
  cancelAnimationFrame(fadeId)
  const start=performance.now(), from=audio.map(a=>a.volume)
  function ramp(now){
    if(seq!==mixOp)return
    const k=immediate?1:clamp((now-start)/80,0,1)
    audio.forEach((a,i)=>a.volume=outputGain(from[i]+(values[i]-from[i])*k))
    if(k<1) fadeId=requestAnimationFrame(ramp)
  }
  ramp(start)
}
const sliders=labels.map((label,i)=>{
  const l=node($('gains'),'label',label),out=node(l,'output'),input=node(l,'input')
  input.type='range'
  input.setAttribute('aria-label',label+'音量')
  input.oninput=()=>{
    out.value=input.value+'%'
    preset='自定义'
    highlightPreset()
    mix(sliders.map(s=>+s.input.value/100))
  }
  return {input,out}
})
function highlightPreset(){
  for(const el of $('presets').children) active(el,el.textContent===preset)
}
function selectPreset(name,immediate=false){
  preset=name
  const gains=sliders.map(({input,out},i)=>{
    const v=presets[name].includes(i)?1:0
    input.value=v*100
    out.value=input.value+'%'
    return v
  })
  highlightPreset()
  mix(gains,immediate)
}
for(const name in presets) node($('presets'),'button',name).onclick=()=>selectPreset(name)
selectPreset('纯吉他',true)

function transition(next){
  state=next
  $('recover').hidden=state!=='autoplay_blocked'
  $('play').innerHTML='<i>'+icon(intent?'pause':'play')+'</i>'
  $('play').title=intent?'暂停':'播放'
  $('play').setAttribute('aria-label',$('play').title)
}
function stopAll(){
  if(audio.some(a=>!a.paused)) pauses++
  for(const a of audio) a.pause()
}
let cancelWait=()=>{}
function fail(err,seq){
  if(seq!==transportOp || state==='error') return
  cancelWait()
  transportOp=++opSeq
  intent=false
  stopAll()
  requested=null
  if(err?.name==='NotAllowedError'){
    for(const a of audio) a.currentTime=0
    transition('autoplay_blocked')
  }else transition('error')
  paint(true)
}
function command(run,target=null){
  cancelWait()
  const seq=transportOp=++opSeq
  const timer=setTimeout(()=>fail(new Error('音轨启动或定位超时'),seq),10000)
  cancelWait=()=>clearTimeout(timer)
  intent=run
  requested=target===null?null:clamp(target,0,duration)
  if(!run) stopAll()
  if(requested!==null) seeks++
  transition(requested===null?'ready':'seeking')
  // Call every play() in the initiating gesture, before awaiting any result.
  const starts=audio.map(a=>{
    try{
      a.playbackRate=rate
      if(requested!==null) a.currentTime=requested
      return run?a.play():undefined
    }catch(error){return Promise.reject(error)}
  })
  Promise.all(starts).then(()=>{
    function finish(){
      if(seq!==transportOp) return
      if(audio.some(a=>a.seeking)){setTimeout(finish,12);return}
      cancelWait()
      requested=null
      lastCheck=0
      transition(run?'playing':'ready')
      paint()
    }
    finish()
  }).catch(error=>fail(error,seq))
  paint(target!==null)
}
const seek=t=>command(intent,clamp(t,0,duration))
function toggle(){
  if(intent) command(false,requested)
  else command(true,state==='ended'||master.ended||master.currentTime>=duration-.01?0:requested)
}
$('play').onclick=$('recover').onclick=toggle
function inspectDrift(now){
  if(now-lastCheck<120 || master.seeking || master.paused) return
  lastCheck=now
  const t=master.currentTime
  for(const a of audio.slice(1)){
    if(a.seeking || a.ended) continue
    const d=a.currentTime-t
    if(Math.abs(d)>.085){
      a.currentTime=t
      a.playbackRate=rate
      corrections++
    }else{
      const desired=Math.abs(d)<.004?rate:rate-clamp(d*.7,-.035,.035)
      if(Math.abs(a.playbackRate-desired)>.0002) a.playbackRate=desired
    }
  }
}
function boundary(){
  if(!intent || state!=='playing' || master.seeking) return
  if(loop && (master.currentTime>=B || master.ended)){
    loops++
    command(true,A)
  }else if(master.ended){
    transportOp=++opSeq
    intent=false
    stopAll()
    transition('ended')
    paint(true)
  }
}
master.onended=master.ontimeupdate=boundary
for(const a of audio) a.onerror=()=>fail(a.error,transportOp)
for(const v of [.5,.6,.75,.9,1,1.25,1.5]) $('speed').add(new Option(v.toFixed(2)+'×',v,false,v===1))
$('speed').onchange=()=>{
  rate=+$('speed').value
  command(intent,requested)
}

// Both directions follow the same piecewise-linear recording clock.
function interp(table,x,axis=0){
  let lo=0,hi=table.length-1
  while(hi-lo>1){const mid=(lo+hi)>>1;if(table[mid][axis]<=x)lo=mid;else hi=mid}
  const a=table[lo],b=table[hi],k=clamp((x-a[axis])/(b[axis]-a[axis]),0,1)
  return a[1-axis]+k*(b[1-axis]-a[1-axis])
}
function xAt(v,time){
  const t=meta.time_map?interp(meta.time_map,time,1):v.start_tick+(time-v.start_sec)/(v.end_sec-v.start_sec)*(v.end_tick-v.start_tick)
  return interp(v.anchors,t-v.start_tick)
}
function timeAt(v,x){
  const t=interp(v.anchors,x,1)
  return meta.time_map?interp(meta.time_map,t+v.start_tick):v.start_sec+t/(v.end_tick-v.start_tick)*(v.end_sec-v.start_sec)
}
const visitAt=t=>score.visits.find(v=>v.start_sec<=t && t<v.end_sec)
const timeNow=()=>requested??master.currentTime
function visualTime(){
  return timeNow()+(offsetMs/1000)*(state==='playing'?rate:1)
}
function step(delta){
  const t=timeNow(),v=visitAt(t)
  const i=v?v.visit_index+delta:t<score.visits[0].start_sec?0:score.visits.length-1
  seek(score.visits[clamp(i,0,score.visits.length-1)].start_sec)
}
$('prev').onclick=()=>step(-1)
$('next').onclick=()=>step(1)
$('duration').textContent=fmt(duration)
$('seek').max=duration
$('seek').oninput=e=>seek(+e.target.value)

function svg(parent,tag,attrs){
  const el=document.createElementNS('http://www.w3.org/2000/svg',tag)
  for(const k in attrs) el.setAttribute(k,attrs[k])
  parent.append(el)
  return el
}
function box(group,bounds,fill,stroke='none'){
  const [l,t,r,b]=bounds
  svg(group,'rect',{x:l*1000,y:t*1000,width:(r-l)*1000,height:(b-t)*1000,fill,stroke,
    'stroke-width':1.4,'vector-effect':'non-scaling-stroke',rx:2})
}
function refreshLoop(){
  active($('loop'),loop)
  for(const [id,t] of [['a',A],['b',B]]){
    $(id).textContent=t===null?'设 '+id.toUpperCase():id.toUpperCase()+' '+fmt(t)
    active($(id),t!==null)
  }
  $('range').hidden=!loop
  $('range').style.left=A/duration*100+'%'
  $('range').style.width=(B-A)/duration*100+'%'
  for(const p of sheets) p.loop.replaceChildren()
  if(loop) for(const v of score.visits){
    if(v.end_sec<=A || v.start_sec>=B) continue
    const [l,t,r,b]=v.measure_bbox
    const start=Math.max(l,xAt(v,A)),end=Math.min(r,xAt(v,B))
    box(sheets[v.page-1].loop,[start,t,end,b],'rgba(231,169,57,.12)')
    box(sheets[v.page-1].loop,[start,t,end,t+.0025],'#dba34b')
  }
}
$('a').onclick=()=>{A=timeNow();if(B<=A+.08) B=null;loop=B!==null;refreshLoop()}
$('b').onclick=()=>{
  const t=timeNow()
  if(t>(A??0)+.08){A??=0;B=t;loop=true;refreshLoop()}
  else announce('结束位置需晚于起点')
}
$('clear').onclick=()=>{A=B=null;loop=false;refreshLoop()}
$('loop').onclick=()=>{
  if(A===null||B===null){
    const v=current||score.visits[0]
    A=v.start_sec;B=v.end_sec;loop=true
  }else loop=!loop
  refreshLoop()
}
function announce(s){toast=s;toastUntil=performance.now()+2100}
function mark(v){
  pointer=tip=null
  for(const p of sheets){p.live.replaceChildren();p.veil.replaceChildren()}
  if(!v)return
  const {live,veil}=sheets[v.page-1]
  box(live,v.measure_bbox,'rgba(20,91,83,.065)')
  if(part==='guitar'){
    for(const other of score.visits){
      if(other.system_id!==v.system_id||other.display_measure!==v.display_measure) continue
      for(const rect of [other.vocal_bbox,other.variant_bbox]){
        if(!rect)continue
        if(other===v)box(live,rect,'rgba(37,157,116,.084)','#3b9683')
        else box(veil,rect,'rgba(255,255,255,.42)')
      }
    }
  }
  const top=v.staves_y?.[0][0]??v.tab_bbox?.[1]??v.vocal_bbox[1]
  const bottom=v.staves_y?.[2][1]??v.variant_bbox?.[3]??v.vocal_bbox?.[3]??v.tab_bbox[3]
  pointer=svg(live,'line',{y1:top*1000,y2:bottom*1000,stroke:'#c44b2b','stroke-width':2,
      'vector-effect':'non-scaling-stroke',class:'playhead'})
  tip=svg(live,'path',{d:'M-5 -7H5L0 0Z',fill:'#c44b2b'})
}
function showPage(n){
  viewPage=clamp(n,1,sheets.length)
  for(const p of sheets) p.el.hidden=single&&p.n!==viewPage
  $('pageNo').textContent=viewPage+' / '+sheets.length
  $('prevPage').disabled=viewPage<=1
  $('nextPage').disabled=viewPage>=sheets.length
  for(const el of $('pageList').children) active(el,+el.dataset.page===viewPage)
}
function loadImages(){
  framePending=false
  const viewport=stage.getBoundingClientRect()
  const n=current?.page??viewPage
  const keep=new Set([n-1,n,n+1,viewPage])
  if(current){
    const target=score.visits.slice(current.visit_index+1,current.visit_index+4).find(v=>v.page<n)
    if(target) keep.add(target.page)
  }
  for(const p of sheets){
    const r=p.el.getBoundingClientRect()
    if(!p.el.hidden && r.bottom>viewport.top && r.top<viewport.bottom)keep.add(p.n)
    if(keep.has(p.n) && !p.img){
      const img=new Image()
      img.alt=meta.title+' · 第 '+p.n+' 页'
      img.decoding='async'
      img.src=p.src
      p.el.prepend(img)
      p.img=img
    }else if(!keep.has(p.n)&&p.img){
      p.img.removeAttribute('src');p.img.remove();p.img=null
    }
  }
}
function scheduleImages(){
  if(!framePending){framePending=true;requestAnimationFrame(loadImages)}
}
function center(v,force){
  // Some vocal editions have an extra lyrics-review page with no music.
  if(!v && visualTime()>=score.visits.at(-1).end_sec && score.visits.at(-1).page<sheets.length)
    v=score.visits.at(-1)
  const n=v?.page??(visualTime()<score.visits[0].start_sec?1:sheets.length)
  if(viewPage!==n) showPage(n)
  const sheet=sheets[n-1].el
  const r=sheet.getBoundingClientRect(),s=stage.getBoundingClientRect()
  const [l,t,right,b]=v?.measure_bbox??[0,0,1,0]
  const top=r.top+t*r.height-s.top, bottom=r.top+b*r.height-s.top
  if(force||top<6||bottom>stage.clientHeight-12){
    const y=!v&&n===sheets.length?stage.scrollHeight:stage.scrollTop+(top+bottom-stage.clientHeight)/2
    stage.scrollTop=single?0:y
  }
  if(r.left+l*r.width<s.left||r.left+right*r.width>s.right)
    stage.scrollLeft+=r.left-s.left+r.width*(l+right)/2-stage.clientWidth/2
  scheduleImages()
}
function resize(){
  let width=fit?stage.clientWidth-32:Math.min(stage.clientWidth-32,1020)
  if(single)width=Math.min(width,(stage.clientHeight-44)*score.pages[0].width_px/score.pages[0].height_px)
  paper.style.width=Math.round(width*zoom/100)+'px'
  $('scale').textContent=zoom+'%'
  active($('fit'),fit)
  if(follow)center(current,true)
  scheduleImages()
}
function setFollow(on){
  follow=on
  active($('follow'),on)
  $('resume').hidden=on
  if(on)center(current,true)
}
function manual(){
  choices.hidden=true
  if(follow)setFollow(false)
}
stage.addEventListener('wheel',manual,{passive:true})
stage.addEventListener('touchmove',manual,{passive:true})
let drag=null
stage.onpointerdown=e=>{
  const r=stage.getBoundingClientRect()
  if(e.clientX>=r.left+stage.clientWidth||e.clientY>=r.top+stage.clientHeight||e.button===1){
    manual()
    return
  }
  if(e.pointerType==='mouse'&&e.button===0)
    drag={x:e.clientX,y:e.clientY,top:stage.scrollTop,left:stage.scrollLeft,id:e.pointerId}
}
stage.onpointermove=e=>{
  if(!drag || e.pointerId!==drag.id || !(e.buttons&1))return
  const dx=e.clientX-drag.x,dy=e.clientY-drag.y
  if(!stage.hasPointerCapture(e.pointerId)){
    if(Math.hypot(dx,dy)<6)return
    stage.setPointerCapture(e.pointerId)
    stage.classList.add('dragging')
    manual()
  }
  stage.scrollTop=drag.top-dy
  stage.scrollLeft=drag.left-dx
}
stage.onpointerup=stage.onpointercancel=()=>{drag=null;stage.classList.remove('dragging')}
stage.onscroll=()=>{
  if(!follow&&!single){
    const y=stage.getBoundingClientRect().top+stage.clientHeight/2
    const p=sheets.find(p=>p.el.getBoundingClientRect().bottom>=y)
    if(p&&viewPage!==p.n)showPage(p.n)
  }
  scheduleImages()
}
function goPage(n){
  manual()
  showPage(n)
  stage.scrollTop=single?0:sheets[viewPage-1].el.offsetTop-12
  scheduleImages()
}
$('prevPage').onclick=()=>goPage(viewPage-1)
$('nextPage').onclick=()=>goPage(viewPage+1)
$('follow').onclick=()=>setFollow(!follow)
$('resume').onclick=()=>setFollow(true)

function clickScore(e,p){
  const r=p.el.getBoundingClientRect(),x=(e.clientX-r.left)/r.width,y=(e.clientY-r.top)/r.height
  const inside=b=>b&&b[0]<=x&&x<b[2]&&b[1]<=y&&y<b[3]
  const visits=score.visits.filter(v=>v.page===p.n)
  const zone=score.hotspots?.find(z=>z.page===p.n&&inside(z.bbox))
  let options=zone?zone.plays.map(n=>score.visits[n-1]):visits.filter(v=>inside(v.measure_bbox))
  if(!options.length)return
  const index=options.findIndex(v=>v.pass_index===current?.pass_index)
  const selected=options[Math.max(index,0)]
  function jump(v){
    choices.hidden=true
    // Inside a displaced notehead, prefer its actual onset.
    const nearest=v.note_hits.filter(h=>y>=h[2]&&y<=h[3]&&Math.abs(h[1]-x)*r.width<=5)
      .sort((a,b)=>Math.abs(a[1]-x)-Math.abs(b[1]-x))[0]
    const time=nearest&&meta.time_map?interp(meta.time_map,v.start_tick+nearest[0]):timeAt(v,x)
    seek(clamp(time,v.start_sec,v.end_sec-.001))
  }
  jump(selected)
  if(options.length<2)return
  choices.replaceChildren()
  node(choices,'strong','第 '+options.map(v=>v.play_measure).join('/')+' 小节')
  for(const v of options){
    const b=node(choices,'button','第 '+v.pass_index+' 遍  '+fmt(v.start_sec)+(v===selected?' ✓':''))
    active(b,v===selected)
    b.onclick=()=>jump(v)
  }
  choices.hidden=false
  choices.style.left=clamp(e.clientX-70,8,innerWidth-choices.offsetWidth-8)+'px'
  choices.style.top=clamp(e.clientY-choices.offsetHeight-10,8,innerHeight-choices.offsetHeight-8)+'px'
}
document.addEventListener('pointerdown',e=>{if(!choices.contains(e.target))choices.hidden=true})
function switchPart(name){
  for(const s of sheets) s.img?.removeAttribute('src')
  part=name
  score=parts[name]
  current=null
  pointer=tip=null
  choices.hidden=true
  for(const b of $('tabs').children)active(b,b.dataset.part===part)
  $('pdf').href=urls[part+'_pdf']
  $('midi').hidden=!urls[part+'_midi']
  $('midi').href=urls[part+'_midi']||''
  if($('link').checked)selectPreset({guitar:'纯吉他',piano:'纯钢琴',vocal:'单人声'}[part])
  paper.replaceChildren()
  $('pageList').replaceChildren()
  sheets=score.pages.map(page=>{
    const n=page.page,el=node(paper,'div')
    el.className='sheet'
    el.dataset.page=n
    el.style.aspectRatio=page.width_px+'/'+page.height_px
    const back=svg(el,'svg',{viewBox:'0 0 1000 1000',preserveAspectRatio:'none',class:'veil'})
    const front=svg(el,'svg',{viewBox:'0 0 1000 1000',preserveAspectRatio:'none'})
    const p={el,n,src:part+'/'+page.image,veil:back,loop:svg(front,'g',{}),live:svg(front,'g',{})}
    el.onclick=e=>clickScore(e,p)
    const button=node($('pageList'),'button','第 '+n+' 页')
    button.dataset.page=n
    const bars=score.visits.filter(v=>v.page===n).map(v=>v.display_measure)
    if(bars.length)node(button,'small',Math.min(...bars)+' – '+Math.max(...bars)+' 小节')
    button.onclick=()=>goPage(n)
    return p
  })
  refreshLoop()
  viewPage=1
  showPage(1)
  resize()
  paint(true)
  if(!follow)goPage(current?.page??1)
  loadImages()
}
for(const btn of $('tabs').children)btn.onclick=()=>switchPart(btn.dataset.part)
const sections=clock.sections||[]
$('sections').previousElementSibling.hidden=!sections.length
const seen=new Map()
for(const section of sections){
  const label=section.label.replace(/([\u3400-\u9fff])\s*(\d+)$/,'$1 $2'),count=(seen.get(label)||0)+1
  seen.set(label,count)
  const text=sections.filter(s=>s.label===label).length>1?label+' '+count:label
  const btn=node($('sections'),'button',text)
  node(btn,'small',fmt(section.start_sec))
  btn.onclick=()=>{seek(section.start_sec);setFollow(true)}
  node($('marks'),'b').style.left=100*section.start_sec/duration+'%'
}
function paint(force=false){
  const t=timeNow(),visual=visualTime()
  const v=visitAt(visual)
  const before=visual<score.visits[0].start_sec
  const last=score.visits.at(-1)
  const beyond=visual>=last.end_sec
  if(v!==current||force){
    const jump=current&&v&&v.page<current.page&&v.play_measure===current.play_measure+1
    if(jump)announce('↺ 返回共用段 · 第 '+v.pass_index+' 遍')
    current=v
    mark(v)
    if(follow)center(v,force||jump||!v)
    scheduleImages()
  }
  if(v&&pointer){
    const x=xAt(v,visual)*1000
    pointer.setAttribute('x1',x)
    pointer.setAttribute('x2',x)
    tip.setAttribute('transform','translate('+x+' '+pointer.getAttribute('y1')+')')
  }
  const sectionIndex=sections.findLastIndex(s=>s.start_sec<=t)
  for(const [i,el] of [...$('sections').children].entries()){
    const on=i===Math.max(sectionIndex,0)
    if(on!==el.classList.contains('active'))active(el,on)
  }
  const event=score.clock.chords?.find(c=>c.start_sec<=visual&&visual<c.end_sec)
  const chord=part==='guitar' ? event?.guitar_label||event?.label : event?.label
  const paperNumber=v?.paper_label
  const measure=paperNumber&&paperNumber!==String(v.play_measure)
    ? '谱面 '+paperNumber+' · 演奏 '+v.play_measure+'/'+score.visits.length
    : v?'第 '+v.play_measure+'/'+score.visits.length+' 小节':''
  const label=v?[measure,chord||v.chord_label,
     v.total_passes>1?'第 '+v.pass_index+' 遍':''].filter(Boolean).join(' · '):before?'前奏':'尾奏 / 余音'
  if($('status').textContent!==label)$('status').textContent=label
  let msg=performance.now()<toastUntil?toast:''
  if(before&&part==='vocal'&&score.first_bar_sec>0){
    const caption=score.pre_entry_label?.split(/[\s·]/)[0]||'前奏'
    msg=caption+' · 距离第 1 小节还有 '+(score.first_bar_sec-visual).toFixed(1)+' 秒'
  }
  if(beyond)msg='尾奏 / 余音'
  if(state==='error')msg='音频无法播放，请检查曲目文件'
  $('notice').hidden=!msg
  if($('notice').textContent!==msg)$('notice').textContent=msg
  if($('elapsed').textContent!==fmt(t))$('elapsed').textContent=fmt(t)
  $('seek').value=t
  const percent=100*t/duration+'%'
  $('rail').style.background='linear-gradient(to right,#145b53 '+percent+',#e1e7e0 '+percent+')'
}
function frame(now){
  if(state==='playing'){inspectDrift(now);boundary();paint()}
  else if(toastUntil&&now>toastUntil){toastUntil=0;paint()}
  requestAnimationFrame(frame)
}
function setZoom(n){
  zoom=clamp(n,50,220)
  fit=false
  resize()
}
$('minus').onclick=()=>setZoom(zoom-10)
$('plus').onclick=()=>setZoom(zoom+10)
$('scale').onclick=()=>setZoom(100)
$('fit').onclick=()=>{fit=true;zoom=100;resize()}
function mode(one){
  single=one
  active($('single'),one)
  active($('continuous'),!one)
  showPage(viewPage)
  resize()
}
$('single').onclick=()=>mode(true)
$('continuous').onclick=()=>mode(false)
$('drawerToggle').onclick=()=>{
  $('drawer').hidden=!$('drawer').hidden
  active($('drawerToggle'),!$('drawer').hidden)
  resize()
}
function adjust(ms){
  offsetMs=ms
  $('offset').value=ms
  $('ms').value=(ms>0?'+':'')+ms+' ms'
  paint()
}
$('offset').oninput=e=>{adjust(+e.target.value);storage.save()}
$('zero').onclick=()=>{adjust(0);storage.save()}
$('link').onchange=storage.save
const narrow=matchMedia('(max-width:900px)')
function sidebar(open){
  document.body.classList.toggle('closed',!open)
  active($('navToggle'),open)
  resize()
}
$('navToggle').onclick=()=>sidebar(document.body.classList.contains('closed'))
$('full').onclick=async()=>{
  try{if(document.fullscreenElement)await document.exitFullscreen();else await document.documentElement.requestFullscreen()}
  catch{announce('当前窗口不支持全屏');paint()}
}
const responsive=()=>sidebar(!narrow.matches&&!document.fullscreenElement)
document.onfullscreenchange=responsive
narrow.onchange=responsive
window.onresize=resize
const help=document.querySelector('dialog')
$('help').onclick=()=>help.showModal()
for(const [key,text] of Object.entries({'Space':'播放或暂停','←  →':'后退或前进 5 秒','[  ]':'上一小节或下一小节','1  2  3':'切换谱种','F':'自动跟随','L':'开关循环','+  −  0':'放大、缩小、重置','Esc':'关闭浮层或退出全屏'})){
  node(node($('keys'),'div',text),'kbd',key)
}
document.addEventListener('keydown',e=>{
  if(e.key==='Escape'){
    if(help.open)help.close()
    else if(!choices.hidden)choices.hidden=true
    else if(document.fullscreenElement)document.exitFullscreen().catch(()=>{})
    return
  }
  if(help.open||e.altKey||e.ctrlKey||e.metaKey||e.target.closest('input,select,textarea,button,[contenteditable]'))return
  const action={' ':toggle,arrowleft:()=>seek(timeNow()-5),arrowright:()=>seek(timeNow()+5),
    '[':()=>step(-1),']':()=>step(1),'1':()=>switchPart('guitar'),'2':()=>switchPart('piano'),'3':()=>switchPart('vocal'),
    f:()=>setFollow(!follow),l:()=>$('loop').click(),'+':()=>$('plus').click(),'-':()=>$('minus').click(),
    '0':()=>setZoom(100),'?':()=>help.showModal()}[e.key.toLowerCase()]
  if(typeof action==='function'){e.preventDefault();action()}
})
Object.defineProperty(window,'__SMG_FOLLOW__',{get:()=>Object.freeze({
  state,opSeq,master:'guitar',preset,part,rate,offsetMs,follow,page:viewPage,playing:intent,
  audioTime:master.currentTime,visualTime:visualTime(),
  measure:current?.play_measure??null,pass:current?.pass_index??null,
  pauseCount:pauses,seekCount:seeks,loopCount:loops,corrections,A,B,loop,
  decodedImages:sheets.filter(p=>p.img?.naturalWidth).length,loadedImages:sheets.filter(p=>p.img).length,
  tracks:audio.map((a,i)=>({name:tracks[i],time:a.currentTime,paused:a.paused,volume:a.volume,
     seeking:a.seeking,drift:a.currentTime-master.currentTime,preservesPitch:a.preservesPitch}))
})})
switchPart('guitar')
mode(false)
setFollow(true)
responsive()
adjust(offsetMs)
transition('loading')
requestAnimationFrame(frame)
const startup=transportOp
const startupTimer=setTimeout(()=>fail(new Error('音轨加载超时'),startup),15000)
function startWhenReady(){
  if(startup===transportOp && audio.every(a=>a.readyState>=3)) command(true)
}
cancelWait=()=>{
  clearTimeout(startupTimer)
  for(const a of audio){
    a.removeEventListener('canplay',startWhenReady)
    a.removeEventListener('canplaythrough',startWhenReady)
  }
}
for(const a of audio){
  a.addEventListener('canplay',startWhenReady)
  a.addEventListener('canplaythrough',startWhenReady)
}
startWhenReady()
})()
