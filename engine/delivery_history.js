// Only public fallback history ships with the client. Recheck entitlements per opening.
(() => {
  const bundled = __MW_HISTORY__;
  let history = bundled;
  const es = (navigator.language || document.documentElement.lang).startsWith('es');
  const select = (en, spanish) => es ? spanish : en;
  const host = document.createElement('aside');
  host.lang=select('en','es');
  host.setAttribute('aria-label',select('Release information','Información de versión'));
  const root = host.attachShadow({mode:'open'});
  function el(tag,parent,text='',lang){
    const n=document.createElement(tag);
    if(lang)n.lang=lang;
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
  const details=['action','restriction','migration','deadline'];
  const filled=value=>typeof value==='string' && value.trim().length>0;
  function validNote(note){
    const fields=['title','body',...details.filter(k=>Object.hasOwn(note,k))];
    return fields.every(k=>filled(note[k])) &&
      (!Object.hasOwn(note,'es') || fields.every(k=>filled(note.es?.[k])));
  }
  // A service-only update may precede the loaded build. Every version
  // shared with the bundle must still describe the same client.
  function position(data,selection){
    const entries=data?.history;
    if(data?.schema!==1 || !Array.isArray(entries))throw Error();
    const known=new Map(bundled.map(e=>[e.version,e.client_version]));
    const seen=new Set();
    for(const e of entries){
      if(!filled(e.version) || seen.has(e.version) || !filled(e.date) ||
        (e.client_version!==undefined && !filled(e.client_version)) ||
        (known.has(e.version) && known.get(e.version)!==e.client_version) ||
        (!seen.has(v) && e.version!==v && e.client_version!==client) ||
        !Array.isArray(e.notes) || !e.notes.every(validNote))throw Error();
      seen.add(e.version);
    }
    const index=selection===undefined ? 0 : entries.findIndex(e=>e.version===selection);
    if(!seen.has(v) || index<0)throw Error();
    return index;
  }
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
  const notice=el('small',dialog);
  notice.setAttribute('role','status');
  const status=el('small',dialog);
  status.setAttribute('role','status');
  let i=0,selection,copyId=0;
  function clearCopy(){
    ++copyId;
    status.textContent='';
  }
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
      const lang=es && note.es ? 'es' : 'en';
      el('h3',body,data.title,lang);
      el('p',body,data.body,lang);
      for(const field of details){
        if(data[field])el('p',body,data[field],lang);
      }
    }
    const focused=root.activeElement;
    older.disabled=i===history.length-1;
    next.disabled=i===0;
    // Disabling the focused button drops keyboard users out of the controls.
    if((focused===older || focused===next) && focused.disabled){
      const other=focused===older ? next : older;
      (other.disabled ? close : other).focus();
    }
  }
  copy.onclick=async()=>{
    clearCopy();
    const id=copyId;
    const value=history[i].version;
    const current=()=>id===copyId && dialog.open;
    selection=value;
    try{
      await navigator.clipboard.writeText(value);
      if(current())status.textContent=select('Copied version ','Versión copiada ')+value;
    }catch{
      if(!current())return;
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
    selection=undefined;
    body.replaceChildren();
    notice.textContent='';
    clearCopy();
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
      if(dialog.open && controller===pending && !controller.signal.aborted){
        const index=position(data,selection);
        history=data.history;
        show(index);
      }
    } catch {
      if(dialog.open && controller===pending)notice.textContent=select(
        'Live updates unavailable. Showing bundled notes.','Sin conexión. Se muestran las notas incluidas.');
    } finally {clearTimeout(timeout)}
  };
  function navigate(n){
    clearCopy();
    selection=history[n].version;
    show(n);
  }
  next.onclick=()=>navigate(i-1);
  older.onclick=()=>navigate(i+1);
  close.onclick=()=>dialog.close();
  document.body.append(host);
})();
