(() => {
  const buttons=[...document.querySelectorAll('#export-actions button')];
  const status=document.getElementById('export-status'), links=document.getElementById('export-links');
  let busy=false, lastProject;
  function sync(){
    const state=window.guitarPrintContext?.();
    for(const button of buttons)button.disabled=busy||!state?.ready;
    if(lastProject!==state?.project){lastProject=state?.project;status.textContent='';links.replaceChildren();}
  }
  for(const button of buttons)button.onclick=async()=>{
    busy=true;sync();links.replaceChildren();
    try{
      const result=await window.saveRightHandScore(button.dataset.format,message=>{status.textContent=message;});
      status.textContent='已保存（'+result.pages+' 页）';
      for(const [kind,path] of Object.entries(result.paths)){
        const line=document.createElement('p');line.textContent=path+'　';
        const link=document.createElement('a');link.target='_blank';link.rel='noopener';
        link.textContent=kind==='pdf'?'打开 PDF':'查看第 1 页';
        link.href=kind==='pdf'?result.job.downloads.pdf+'?view=1':result.job.images[0];
        line.append(link);links.append(line);
      }
    }catch(e){status.textContent='保存失败：'+e.message;}
    finally{busy=false;sync();}
  };
  window.addEventListener('guitar-print-context',sync);sync();
})();