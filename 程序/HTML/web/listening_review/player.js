'use strict';
const pack = JSON.parse(document.getElementById('pack').textContent);
const $ = id => document.getElementById(id);
const cards = pack.cards, byId = Object.fromEntries(cards.map(c => [c.id,c]));
const storageKey = 'listening.answers.' + pack.version + '.' + pack.digest;
const levelsKey = 'listening.player.levels.v1';
const names = {master:'总音量', vocal:'原唱人声', backing:'原曲伴奏', ref:'谱上示范'};
const initial = {master:80, vocal:75, backing:55, ref:100};
function cached(key, fallback) {
    try { return JSON.parse(localStorage.getItem(key)) || fallback; } catch { return fallback; }
}
function persist(key,data) {
    try { localStorage.setItem(key, JSON.stringify(data)); return true; }
    catch { $('notice').textContent='浏览器未能暂存，请用“导出答复”保存。'; return false; }
}
const saved = cached(storageKey, {});
const prefs = cached(levelsKey, {});
const levels = {}, lastLevel = {};
for (const k of Object.keys(initial)) {
    const v=prefs.levels?.[k], old=prefs.last?.[k];
    levels[k]=Number.isInteger(v)&&v>=0&&v<=150?v:initial[k];
    lastLevel[k]=old>0&&old<=150?old:initial[k];
}
const answers = {...pack.accepted};
function validAnswer(c,r) {
    return r && (r.choice===null || c.options.includes(r.choice)) &&
        typeof r.memo==='string' && Array.isArray(r.marks);
}
for(const c of cards) if(validAnswer(c,saved.answers?.[c.id])) answers[c.id]=saved.answers[c.id];
function answer(c) { return answers[c.id] ||= {choice:null, memo:'',marks:[]}; }
function save() {
    if(persist(storageKey,{answers,last:card.id})) $('save').textContent='答复已暂存';
}
const reviewIds=pack.reviewIds?.length?pack.reviewIds:cards.map(c=>c.id);
let card=byId[saved.last], scene='', variant='A', position=0, running=null, generation=0, pending=false;
if(!card||!reviewIds.includes(card.id))card=byId[reviewIds.find(id=>!answer(byId[id]).choice)||reviewIds[0]];
let ctx=null, master=null, cacheId=null, buffers=null;
const tones={solo:'只听示范',compare:'对照听',vocal:'只听原唱人声',backing:'只听原伴奏',mix:'原版录音',difference:'只听多出的音',cue:'人声＋字头提示'};
function stamp(t) {const n=Math.round(t*100);return Math.floor(n/6000)+':'+((n%6000)/100).toFixed(2).padStart(5,'0');}
function button(parent,label,fn,pressed) {
    const b=document.createElement('button'); b.textContent=label; b.onclick=fn;
    if(pressed!==undefined)b.setAttribute('aria-pressed',String(pressed));parent.append(b);return b;
}
function visible() {return $('showAll').checked ? cards : reviewIds.map(id=>byId[id]);}
function menu() {
    const list=visible(); $('part').replaceChildren();
    for(const c of list) {
        const opt=new Option((answer(c).choice?'✓ ':'')+c.id+' '+c.song.split(' - ').at(-1),c.id);
        $('part').append(opt);
    }
    $('part').value=card.id;
    $('prev').disabled=list.indexOf(card)===0;
    $('next').disabled=list.indexOf(card)===list.length-1;
    const done=cards.filter(c=>answer(c).choice).length;
    $('count').textContent='本批已答 '+done+' / '+cards.length+' 题';
}
function bounds() {
    if(scene==='solo'||scene==='difference'){
        const [a,b]=card.soloWindow || [card.start,card.end];
        return [Math.max(card.start,a),Math.min(card.end,b)];
    }
    return [card.start,card.end];
}
function now() {
    return running?Math.min(running.end,running.from+Math.max(0,ctx.currentTime-running.at)):position;
}
function halt() {
    const hold=now(); generation++; pending=false;
    if(running){
        for(const s of running.sources){s.onended=null;try{s.stop();}catch{}s.disconnect();}
        for(const n of running.gains)n.disconnect();
        running=null;
    }
    position=hold;$('play').textContent='播放';
}
function routes() {
    if(scene==='compare') return card.topic==='和弦性质' ? [['backing','backing',.68],[variant,'ref',1]] :
        [['vocal','vocal',.83],['backing','backing',.21],[variant,'ref',1]];
    if(scene==='cue')return [['vocal','vocal',1],['cue','ref',1]];
    if(scene==='solo')return [[variant,'ref',1]];
    if(scene==='difference')return [['difference','ref',1]];
    if(scene==='mix')return [['mix',null,1]];
    return [[scene,scene,1]];
}
function applyLevels() {
    if(!ctx)return;
    const apply=(node,value)=>{node.gain.cancelScheduledValues(ctx.currentTime);node.gain.setTargetAtTime(value,ctx.currentTime,.008);};
    apply(master,levels.master/100);
    if(running)for(const [i,[,key,factor]] of running.routes.entries())
        apply(running.gains[i],factor*(key?levels[key]/100:1));
}
async function loadTracks(c,keys) {
    if(cacheId!==c.id){cacheId=c.id;buffers=new Map();}
    const local=buffers;
    return Promise.all(keys.map(k=>{
        if(!local.has(k)){
            const raw=Uint8Array.from(atob(c.audio[k]),ch=>ch.charCodeAt(0));
            local.set(k,ctx.decodeAudioData(raw.buffer).catch(e=>{local.delete(k);throw e;}));
        }
        return local.get(k);
    }));
}
async function play() {
    halt();const seq=generation;pending=true;$('play').textContent='载入中…';
    try {
        if(!ctx){
            ctx=new AudioContext();master=ctx.createGain();
            const limit=ctx.createDynamicsCompressor();
            limit.threshold.value=-3;limit.knee.value=1;limit.ratio.value=18;limit.attack.value=.003;limit.release.value=.10;
            master.gain.value=levels.master/100;master.connect(limit).connect(ctx.destination);
        }
        await ctx.resume();
        if(generation!==seq)return;
        const selection=routes(),current=card;
        const tracks=await loadTracks(current,selection.map(row=>row[0]));
        if(generation!==seq)return;
        const [left,right]=bounds(),from=position<left||position>=right-.018?left:position;
        const at=ctx.currentTime+.025,duration=Math.min(right-from,...tracks.map(b=>b.duration-(from-current.start)));
        if(duration<=0)throw Error('录音超出选段');
        const run={at,from,end:from+duration,sources:[],gains:[],routes:selection};running=run;
        for(const [i,buffer] of tracks.entries()){
            const src=ctx.createBufferSource(),g=ctx.createGain(),[,key,factor]=selection[i];
            src.buffer=buffer;g.gain.value=factor*(key?levels[key]/100:1);
            src.connect(g).connect(master);run.sources.push(src);run.gains.push(g);
        }
        run.sources[0].onended=()=>{
            if(generation!==seq)return;
            halt();position=right;
            if($('loop').checked){position=left;play();}else draw();
        };
        for(const src of run.sources)src.start(at,from-current.start,duration);
        pending=false;$('play').textContent='暂停';draw();
    }catch(e){if(generation===seq){halt();$('notice').textContent='音频未能播放。'+e.message;}}
}
function replay(){halt();position=bounds()[0];play();}
function controls(){
    $('versions').replaceChildren();$('modes').replaceChildren();
    if(card.audio.B)for(const key of ['A','B'])button($('versions'),card.variantNames[key],()=>{
        variant=key;if(!['solo','compare'].includes(scene))scene=card.startScene;controls();replay();
    },variant===key);
    const modes=['compare','solo','vocal','backing','mix'];
    if(card.audio.difference)modes.splice(2,0,'difference');
    if(card.audio.cue)modes.splice(2,0,'cue');
    for(const v of modes)button($('modes'),tones[v],()=>{scene=v;controls();replay();},scene===v);
}
function mixers(){
    $('mixers').replaceChildren();
    for(const key of Object.keys(names)){
        const strip=document.createElement('div');strip.className='strip';
        const lab=document.createElement('label'),slider=document.createElement('input'),out=document.createElement('output');
        slider.type='range';slider.min=0;slider.max=150;slider.step=1;slider.id='volume-'+key;lab.htmlFor=slider.id;lab.textContent=names[key];
        strip.append(lab,slider,out);
        const mute=button(strip,'静音',()=>change(levels[key]?0:lastLevel[key]));
        function refresh(){slider.value=levels[key];out.textContent=levels[key]+'%';mute.textContent=levels[key]?'静音':'恢复';mute.setAttribute('aria-label',names[key]+mute.textContent);slider.setAttribute('aria-valuetext',out.textContent);}
        function change(v){levels[key]=v;if(v>0)lastLevel[key]=v;refresh();applyLevels();persist(levelsKey,{levels,last:lastLevel});}
        slider.oninput=()=>change(Number(slider.value));refresh();$('mixers').append(strip);
    }
}
function draw(){
    const cn=$('wave'),rect=cn.getBoundingClientRect(),w=rect.width,h=rect.height,dpr=window.devicePixelRatio||1;
    if(!w)return;
    if(cn.width!==Math.round(w*dpr)||cn.height!==Math.round(h*dpr)){cn.width=Math.round(w*dpr);cn.height=Math.round(h*dpr);}
    const g=cn.getContext('2d'),x=t=>(t-card.start)*w/(card.end-card.start);
    g.setTransform(dpr,0,0,dpr,0,0);g.clearRect(0,0,w,h);g.fillStyle='#d8eadf';g.fillRect(x(card.a),15,Math.max(2,x(card.b)-x(card.a)),h-19);
    g.fillStyle='#647f73';g.fillRect(0,h*.54,w,1);const peaks=card.peaks;
    for(let i=0;i<w;i+=2){const amp=peaks[Math.min(peaks.length-1,Math.floor(i/w*peaks.length))]*h*.38;g.fillRect(i,h*.54-amp,1.5,Math.max(1,2*amp));}
    g.font='12px sans-serif';for(const [t,n] of card.bars){g.fillStyle='#42658b';g.fillRect(x(t),16,1,h-20);g.fillText(n,x(t)+2,12);}
    if(card.demoFocus){g.fillStyle='#b26b3e';g.fillRect(x(card.demoFocus[0]),h-8,Math.max(2,x(card.demoFocus[1])-x(card.demoFocus[0])),3);}
    const t=now();g.fillStyle='#b83a26';g.fillRect(x(t),15,2,h-17);
    $('pos').textContent=stamp(t)+' / '+stamp(bounds()[1]);
    const hit=card.printed.filter(([s])=>s<=t).at(-1);$('lyrics').textContent=(card.phrase||'')+(hit&&t-hit[0]<1.5?'　谱上唱到「'+hit[1]+'」':'');
}
function displayAnswer(){
    const a=answer(card);$('choices').replaceChildren();
    for(const opt of card.options)button($('choices'),opt,()=>{a.choice=opt;save();displayAnswer();menu();},opt===a.choice);
    $('memo').value=a.memo;$('marks').replaceChildren();
    for(const [i,m] of a.marks.entries()){
        const r=document.createElement('div'),n=document.createElement('input');r.className='row';
        r.append(document.createTextNode(stamp(m.time)));n.value=m.note||'';n.setAttribute('aria-label','位置备注');n.oninput=()=>{m.note=n.value;save();};r.append(n);
        button(r,'移除',()=>{a.marks.splice(i,1);save();displayAnswer();});$('marks').append(r);
    }
}
function reach(c){
    if(!c)return;halt();card=c;variant='A';scene=c.startScene;position=bounds()[0];
    $('song').textContent=c.song;$('ask').textContent=c.prompt;
    $('prior').textContent=pack.previous?.[c.id]?'上次备注　'+pack.previous[c.id]:'';
    $('links').replaceChildren();
    for(const [title,url] of Object.entries(c.pdf)){const a=document.createElement('a');a.className='pdf';a.textContent=title;a.href=url;a.target='_blank';a.rel='noopener';$('links').append(a);}
    controls();displayAnswer();menu();draw();save();
}
function move(n){const list=visible();reach(list[list.indexOf(card)+n]);}
function download(){
    const rows=cards.map(c=>({id:c.id,song:c.song,a:c.a,b:c.b,topics:[c.topic],...answer(c)}));
    const n=rows.filter(x=>x.choice).length;
    const doc={schema:1,batch:pack.version,catalog_sha256:pack.digest,player:2,exported:new Date().toISOString(),answered:n,total:cards.length,answers:rows};
    const url=URL.createObjectURL(new Blob([JSON.stringify(doc,null,2)],{type:'application/json'}));
    const link=document.createElement('a');link.href=url;link.download=pack.answerName+(n===cards.length?'':'_部分')+'.json';link.click();setTimeout(()=>URL.revokeObjectURL(url),2000);
}
$('file').onchange=async e=>{
    try{
        const doc=JSON.parse(await e.target.files[0].text());
        if(doc.batch!==pack.version||doc.catalog_sha256!==pack.digest||!Array.isArray(doc.answers))throw Error('题单不同');
        let n=0;
        for(const row of doc.answers){const c=byId[row.id];if(!c||!validAnswer(c,row))continue;
            if(doc.exported===pack.previousExport&&pack.previous?.[c.id])continue;
            if(row.choice||row.memo||row.marks.length){answers[row.id]={choice:row.choice,memo:row.memo,marks:row.marks};n++;}
        }
        reach(card);$('notice').textContent='已恢复 '+n+' 条答复';
    }catch(err){$('notice').textContent='无法导入。'+err.message;}e.target.value='';
};
$('restore').onclick=()=>$('file').click();$('export').onclick=download;
$('part').onchange=e=>reach(byId[e.target.value]);$('prev').onclick=()=>move(-1);$('next').onclick=()=>move(1);
$('showAll').onchange=()=>{const list=visible();reach(list.includes(card)?card:list[0]);};
$('play').onclick=()=>running||pending?halt():play();$('again').onclick=replay;
$('wave').onclick=e=>{const was=running||pending;halt();const r=$('wave').getBoundingClientRect();const [a,b]=bounds();position=Math.max(a,Math.min(b,card.start+(e.clientX-r.left)/r.width*(card.end-card.start)));draw();if(was)play();};
$('mark').onclick=()=>{answer(card).marks.push({time:+now().toFixed(3),family:card.topic,note:''});displayAnswer();save();};
$('memo').oninput=e=>{answer(card).memo=e.target.value;save();};
$('advance').onclick=()=>{save();const list=visible(),i=list.indexOf(card);const target=list.slice(i+1).concat(list.slice(0,i)).find(c=>!answer(c).choice);if(target)reach(target);else $('notice').textContent='这组已到最后，可以导出答复。';};
$('defaults').onclick=()=>{Object.assign(levels,initial);Object.assign(lastLevel,initial);persist(levelsKey,{levels,last:lastLevel});mixers();applyLevels();};
$('header').textContent=pack.title;document.title=pack.title;
$('showAll').checked=reviewIds.length===cards.length;
mixers();reach(card);window.addEventListener('resize',draw);
function frame(){if(running)draw();requestAnimationFrame(frame);}requestAnimationFrame(frame);
