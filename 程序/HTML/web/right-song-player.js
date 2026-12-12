/* 整曲共用一个声卡时钟。谱中 tick 按速度表换算到原录音秒数。 */
(() => {
  const $ = id => document.getElementById(id);
  const roles = ['vocals','mix','guitar'];
  let song=null, tracks={}, context, master, sources=[], gains={}, cache=new Map();
  let offset=0, started=null, sequence=0, pending=false, frame;
  const time=()=>Math.min(song?.duration||0, Math.max(0,offset+(started===null?0:context.currentTime-started)));
  const stamp=t=>Math.floor(t/60)+':'+String(Math.floor(t%60)).padStart(2,'0');
  function display(){
    const t=time(), duration=song?.duration||0;
    $('song-seek').value=t;
    $('audio-time').textContent=stamp(t)+' / '+stamp(duration);
    $('play').textContent=pending?'取消加载':started===null?'播放全曲':'暂停';
    if(started!==null){
      if(t>=duration){pause();return;}
      frame=requestAnimationFrame(display);
    }
  }
  function pause(){
    offset=time();started=null;sequence++;pending=false;cancelAnimationFrame(frame);
    for(const source of sources){source.stop();source.disconnect();}
    sources=[];display();
  }
  function mixer(){
    if(context)return;
    context=new AudioContext({sampleRate:24000});
    master=context.createDynamicsCompressor();master.threshold.value=-3;master.connect(context.destination);
    for(const role of roles){
      const gain=context.createGain();gain.connect(master);gains[role]=gain;
      gain.gain.value=Number($('gain-'+role).value)/100;
    }
  }
  function buffer(url){
    if(!cache.has(url)){
      const controller=new AbortController();
      const promise=fetch(url,{signal:controller.signal}).then(response=>{
        if(!response.ok)throw new Error('读取音轨失败');return response.arrayBuffer();
      }).then(bytes=>context.decodeAudioData(bytes));
      cache.set(url,{promise,controller});
      promise.catch(()=>{if(cache.get(url)?.promise===promise)cache.delete(url);});
    }
    return cache.get(url).promise;
  }
  function prune(){
    const used=new Set(Object.values(tracks).filter(Boolean).map(track=>track.url));
    for(const [url,entry] of cache)if(!used.has(url)){entry.controller.abort();cache.delete(url);}
  }
  async function play(){
    if(!tracks.guitar)return;
    pause();if(offset>=song.duration-.01)offset=0;
    const token=sequence;pending=true;display();$('player-status').textContent='正在准备整曲音轨…';
    try{
      mixer();await context.resume();
      if(sequence!==token)return;
      const layers=await Promise.all(roles.filter(role=>tracks[role]).map(async role=>{
        const track=tracks[role];return {role,track,audio:await buffer(track.url)};
      }));
      if(sequence!==token)return;
      started=context.currentTime+.025;
      for(const {role,track,audio} of layers){
        const from=offset-track.origin;
        if(from>=audio.duration)continue;
        const node=context.createBufferSource();node.buffer=audio;node.connect(gains[role]);
        node.start(started+Math.max(0,-from),Math.max(0,from));sources.push(node);
      }
      pending=false;$('player-status').textContent='';display();
    }catch(e){
      if(sequence===token){pause();$('player-status').textContent='整曲试听未能开始：'+e.message;}
    }
  }
  function seek(t, resume){
    pause();offset=Math.min(song?.duration||0,Math.max(0,t));display();if(resume)play();
  }
  function invalidate(){
    pause();tracks.guitar=null;
    for(const id of ['play','restart','song-seek'])$(id).disabled=true;
    $('player-status').textContent='';
  }
  function setSong(info){
    invalidate();song=info;offset=0;tracks={...info?.tracks};prune();
    $('song-seek').max=song?.duration||0;
    for(const role of roles){
      const input=$('gain-'+role);input.disabled=role!=='guitar'&&!tracks[role];
      input.previousElementSibling.textContent=input.disabled?'无音轨':input.value+'%';
    }
    display();
  }
  function setTrack(track){
    tracks.guitar=track;prune();
    for(const id of ['play','restart','song-seek'])$(id).disabled=false;
    display();
  }
  for(const role of roles){
    const input=$('gain-'+role);
    input.addEventListener('input',()=>{
      input.previousElementSibling.textContent=input.value+'%';
      if(context)gains[role].gain.setTargetAtTime(Number(input.value)/100,context.currentTime,.01);
    });
  }
  $('play').onclick=()=>pending||started!==null?pause():play();
  $('restart').onclick=()=>seek(0,true);
  $('song-seek').oninput=e=>seek(Number(e.target.value),started!==null||pending);
  function interpolate(points,x){
    if(points.length===1)return points[0][1];
    let i=points.findIndex(p=>p[0]>=x);if(i<0)i=points.length-1;if(i===0)i=1;
    const [a,b]=points.slice(i-1,i+1);return a[1]+(b[1]-a[1])*(x-a[0])/(b[0]-a[0]||1);
  }
  function bindScore(doc){
    doc.addEventListener('click',event=>{
      if(!tracks.guitar||!song)return;
      const row=event.target.closest('.score-row'), svg=row?.querySelector('svg');
      if(!svg)return;
      const bars=[...svg.querySelectorAll('g[data-shared-tab]')];
      const measures=[...svg.querySelectorAll('[data-source-measure]')].filter(n=>Number(n.dataset.vocalPass||1)===1);
      const point=svg.createSVGPoint();point.x=event.clientX;point.y=event.clientY;
      const x=point.matrixTransform(svg.getScreenCTM().inverse()).x;
      let tick=null;
      const vocal=event.target.closest('[data-source-measure]');
      const glyph=event.target.closest('[data-start-tick]');
      if(glyph && vocal)tick=song.measures[Number(vocal.dataset.sourceMeasure)-1][0]+Number(glyph.dataset.startTick);
      else if(glyph && bars.some(group=>group.contains(glyph)))tick=Number(glyph.dataset.startTick);
      else{
        for(const [i,group] of bars.entries()){
          const line=group.querySelector('.tab-string-line');
          if(!line || x>line.x2.baseVal.value && i<bars.length-1)continue;
          const number=Number(measures[i]?.dataset.sourceMeasure || Number(row.dataset.firstMeasure)+i);
          const bounds=song.measures[number-1];if(!bounds)break;
          const [a,b]=bounds, end=line.x2.baseVal.value;
          const anchors=new Map([[line.x1.baseVal.value,a],[end,b]]);
          [...group.querySelectorAll('text[y="489"]')].forEach((n,j)=>anchors.set(Number(n.getAttribute('x')),a+j*480));
          for(const stem of group.querySelectorAll('[data-rhythm-tick][x1]'))anchors.set(Number(stem.getAttribute('x1')),Number(stem.dataset.rhythmTick));
          tick=Math.max(a,Math.min(b,interpolate([...anchors].sort((l,r)=>l[0]-r[0]),x)));break;
        }
      }
      if(Number.isFinite(tick))seek(interpolate(song.clock,tick),true);
    });
  }
  window.rightSongPlayer={setSong, setTrack, invalidate, bindScore};
})();