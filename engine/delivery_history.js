// Only public fallback history ships with the client. Recheck entitlements per opening.
(() => {
  const bundled = __MW_HISTORY__;
  let history = bundled;
  const es = (navigator.language || document.documentElement.lang).startsWith('es');
  const select = (en, spanish) => es ? spanish : en;
  const host = document.createElement('aside');
  host.setAttribute('aria-label',select('Release information','Información de versión'));
  const root = host.attachShadow({mode:'open'});
  function el(tag,parent,text=''){
    const n=document.createElement(tag);
    n.textContent=text;
    parent.append(n);
    return n;
  }
  el('style',root,`:host{all:initial;font:16px/1.5 system-ui;color:#192630}
    button{color:#16314d;background:#fff;border:1px solid #678;min-height:40px;
           font:inherit;cursor:pointer;border-radius:8px;padding:4px 12px}
    button:hover{background:#edf5ff} button:focus-visible{outline:3px solid #1372cc}
    button.version{position:fixed;bottom:8px;right:8px;z-index:2147483646}
    dialog{max-width:min(30rem,80vw);max-height:75vh;color:#16243c;
           background:#fff;border:none;border-radius:15px;padding:20px;overflow:auto}
    dialog::backdrop{background:#00153090}
    h2,h3,p{margin:0 0 10px;overflow-wrap:anywhere}
    section{border-top:1px solid #dedede;margin-top:15px;padding:15px 0}
    nav{display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap}`);
  const v=history[0].version;
  const client=history[0].client_version || v;
  const button=el('button',root,'v'+v);
  button.className='version';
  button.setAttribute('aria-label',select('Version '+v+', view release notes','Versión '+v+', ver novedades'));
  const dialog=el('dialog',root);
  dialog.setAttribute('aria-label',select('Release history','Historial de versiones'));
  const nav=el('nav',dialog);
  const next=el('button',nav,select('Newer','Siguiente'));
  const older=el('button',nav,select('Older','Anterior'));
  const close=el('button',nav,select('Close','Cerrar'));
  const copy=el('button',nav,select('Copy version','Copiar versión'));
  const body=el('section',dialog);
  body.setAttribute('aria-live','polite');
  let i=0;
  function show(n){
    i=n;
    const release=history[i];
    body.replaceChildren();
    el('h2',body,select('Version ','Versión ')+release.version);
    if(release.client_version){
      el('p',body,select('Service update · Client ','Actualización del servicio · Cliente ')+release.client_version);
    }
    el('time',body,release.date);
    for(const note of release.notes){
      const data=es && note.es || note;
      el('h3',body,data.title);
      el('p',body,data.body);
      for(const field of ['action','restriction','migration','deadline']){
        if(data[field])el('p',body,data[field]);
      }
    }
    older.disabled=i===history.length-1;
    next.disabled=i===0;
  }
  const status=el('small',dialog);
  status.setAttribute("role","status");
  copy.onclick=async()=>{
    const value=history[i].version;
    try{
      await navigator.clipboard.writeText(value);
      status.textContent=select('Copied version ','Versión copiada ')+value;
    }catch{
      const input=el('input',status);
      input.readOnly=true;
      input.setAttribute('aria-label',select('Copy version','Copiar versión'));
      input.value=value;
      input.select();
    }
  };
  let pending;
  function forget(){
    pending?.abort();
    history=bundled;
    body.replaceChildren();
    status.textContent="";
  }
  // A queued close may belong to the previous opening. The click handler
  // already discarded that history before rendering this session.
  dialog.addEventListener("close",()=>{if(!dialog.open)forget()});
  window.addEventListener("pagehide",()=>{dialog.close(); forget()});
  window.addEventListener("millwright-audience-change",()=>{dialog.close(); forget()});
  button.onclick=async()=>{
    forget();
    show(0);
    dialog.showModal();
    const controller=pending=new AbortController();
    const timeout=setTimeout(()=>controller.abort(),5000);
    try {
      const r=await fetch('/notes.json',{cache:'no-store',credentials:'same-origin',
        mode:'same-origin',redirect:'error',signal:controller.signal});
      if(!r.ok)throw Error();
      const data=await r.json();
      const sameClient=data.history?.[0]?.client_version===client &&
        data.history.some(entry=>entry.version===v);
      if(data.schema!==1 || (data.history?.[0]?.version!==v && !sameClient) ||
        !data.history.every(entry=>typeof entry.version==='string' && Array.isArray(entry.notes) &&
          entry.notes.every(n=>typeof n?.title==='string' && typeof n.body==='string')))throw Error();
      if(dialog.open && controller===pending && !controller.signal.aborted){
        history=data.history;
        show(Math.min(i,history.length-1));
      }
    } catch {
      if(dialog.open && controller===pending)status.textContent=select(
        'Live updates unavailable. Showing bundled notes.','Sin conexión. Se muestran las notas incluidas.');
    } finally {clearTimeout(timeout)}
  };
  next.onclick=()=>show(i-1);
  older.onclick=()=>show(i+1);
  close.onclick=()=>dialog.close();
  document.body.append(host);
})();
