// Supply captured responses from the isolated running build to a clean browser.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const {createHash}=require("node:crypto");
const read=require("node:fs").readFileSync;
const {html,script,history,design,container,scenario,channel}=JSON.parse(read(0));
// On Linux, D-Bus messages that arrive while the browser starts can crash it. Starting containers sends such messages.
// It also tries every graphics driver of the machine, and a faulty one can hold it up. It draws with its own, which it names here itself.
const env=process.platform==='linux' ? {...process.env,DBUS_SESSION_BUS_ADDRESS:'disabled:',DBUS_SYSTEM_BUS_ADDRESS:'disabled:',VK_ICD_FILENAMES:'/nonexistent'} : process.env;
function crash(error){
  if(error?.name==='TimeoutError') return; // Stopped for taking too long.
  const [,number,name]=/Received signal (\d+)|signal=(SIG[A-Z]+)/.exec(String(error?.message)) || [];
  const known=Object.entries(require('node:os').constants.signals).find(([key,value])=>key===name || value===Number(number));
  // Playwright itself kills a browser that it gives up on, so SIGKILL does not tell who did it.
  return known && known[0]!=='SIGKILL' && `The browser crashed while starting (${known[0]})`;
}
// A fixed layer can cover the version even when a keyboard can focus it.
// Compare the composited button with the same layout minus only its lettering.
async function visibleVersion(button,reader){
  const letters=await button.evaluate(b=>{
    const box=b.getBoundingClientRect(),range=document.createRange();
    return Array.from(b.innerText,(_,i)=>{
      range.setStart(b.firstChild,i);
      range.setEnd(b.firstChild,i+1);
      const r=range.getBoundingClientRect();
      return [Math.ceil(r.left-box.left),Math.floor(r.right-box.left),
              Math.ceil(r.top-box.top),Math.floor(r.bottom-box.top)];
    });
  });
  const options={animations:'disabled',caret:'hide',scale:'css'};
  const label=await button.screenshot(options);
  const blank=await button.screenshot({...options,
    style:'button.version{-webkit-text-fill-color:transparent!important;text-shadow:none!important}'});
  const restored=await button.screenshot(options);
  assert.ok(label.equals(restored),'Running version paint is unstable');
  // Decode in a clean page, outside the application's JavaScript context.
  const contrast=await reader.evaluate(async ({letters,frames})=>{
    async function decode(raw){
      const png=new Blob([Uint8Array.from(atob(raw),c=>c.charCodeAt(0))],{type:'image/png'});
      const image=await createImageBitmap(png);
      const canvas=new OffscreenCanvas(image.width,image.height);
      const ctx=canvas.getContext('2d');
      ctx.drawImage(image,0,0);
      return ctx.getImageData(0,0,canvas.width,canvas.height);
    }
    const [ink,bg]=await Promise.all(frames.map(decode));
    if(ink.width!==bg.width||ink.height!==bg.height)return 0;
    function linear(byte){
      const c=byte/255;
      return c<=0.04045?c/12.92:((c+0.055)/1.055)**2.4;
    }
    function luminance({data},i){
      return 0.2126*linear(data[i])+0.7152*linear(data[i+1])+0.0722*linear(data[i+2]);
    }
    // A single visible character cannot stand in for an obscured build number.
    return Math.min(...letters.map(([left,right,top,bottom])=>{
      let peak=1;
      for(let y=top;y<bottom;y++)for(let x=left;x<right;x++){
        const i=4*(y*ink.width+x);
        const ratio=(luminance(ink,i)+0.05)/(luminance(bg,i)+0.05);
        peak=Math.max(peak,ratio,1/ratio);
      }
      return peak;
    }));
  },{letters,frames:[label,blank].map(frame=>frame.toString('base64'))});
  assert.ok(contrast>=4.5,'Running version text is not visible');
  return {contrast,label:createHash('sha256').update(label).digest('hex'),
          blank:createHash('sha256').update(blank).digest('hex')};
}

(async()=>{
  const browser=await chromium.launch({
    ...(channel === "chrome" ? {channel} : {}),
    env,chromiumSandbox:true,
    args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND',
          '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']
  }).catch(error=>{throw crash(error) || error});
  const evidence=[];
  try{
    const reader=await browser.newPage();
    await reader.context().setOffline(true);
    for(const [width,locale,colorScheme] of [[320,'en-US','light'],[1220,'es-ES','dark']]){
      const c=await browser.newContext({viewport:{width,height:700},locale,colorScheme,
                                        serviceWorkers:'block',acceptDownloads:false});
      c.setDefaultTimeout(2400);
      const headers={'Content-Security-Policy':"default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; connect-src 'self'; frame-src 'none'; form-action 'none'"};
      await c.route('**/*',r=>{
        const url=r.request().url();
        if(url==='https://example.invalid/')return r.fulfill({headers,contentType:'text/html;charset=utf-8',body:html});
        if(url==='https://example.invalid/millwright.js')return r.fulfill({contentType:'text/javascript',body:script});
        if(url==='https://example.invalid/api/booking' && scenario==='waitlist' && width===320){
          const input=r.request().postData();
          if(!input || input.length>500)return r.abort();
          const proxy=`import sys,http.client
c=http.client.HTTPConnection('127.0.0.1',8025,timeout=2)
c.request('POST','/api/booking',sys.stdin.buffer.read(),{'Content-Type':'application/json'})
r=c.getresponse()
assert r.status==200
sys.stdout.buffer.write(r.read(65536))`;
          const reply=require("node:child_process").spawnSync("docker",
              ["exec","-i",container,"/usr/local/bin/python3","-ISc",proxy],
              {input,timeout:4000,maxBuffer:65536});
          if(reply.status===0)return r.fulfill({contentType:'application/json',body:reply.stdout});
        }
        return r.abort();
      });
      const p=await c.newPage();
      await p.goto("https://example.invalid/");
      const journey=[];
      if(scenario==='waitlist' && width===320){
        for(const decision of ['Decline','Accept']){
          for(const text of ['Join waitlist','Simulate earlier opening',decision]){
            await p.getByRole('button',{name:text,exact:true}).click();
            journey.push(text);
          }
          await p.locator('#actions').getByText('Decline').waitFor({state:'detached'});
          assert.equal(await p.locator('#slot').innerText(),decision==='Decline'?'14:00':'10:00');
        }
      }
      await c.setOffline(true);
      const version=history[0].version;
      const button=p.getByRole("button",{name:new RegExp('^(Version|Versión) '+version.replaceAll(".","\\.")+",")});
      assert.equal(await button.innerText(),"v"+version);
      const box=await button.boundingBox();
      assert.ok(box.width>32&&box.height>30&&box.x>=0&&box.y>=0&&box.x+box.width<=width&&box.y+box.height<=700);
      assert.ok(await button.evaluate(e=>parseFloat(getComputedStyle(e).fontSize)>=14));
      const versionPaint=await visibleVersion(button,reader);
      const themeChecks=[];
      for(const rule of design||[]){
        const value=await p.locator(rule.selector).evaluate((e,prop)=>getComputedStyle(e).getPropertyValue(prop),rule.property);
        assert.equal(value,rule[colorScheme],rule.selector);
        themeChecks.push({selector:rule.selector,property:rule.property,value});
      }
      await button.focus();
      await p.keyboard.press("Enter");
      const d=p.getByRole("dialog");
      await d.waitFor();
      const es=(await d.getAttribute('aria-label')).startsWith('Historial');
      assert.equal(es,locale.startsWith('es'));
      assert.ok(await d.getByRole('button',{name:es?'Copiar versión':'Copy version',exact:true}).isVisible());
      for(const [i,release] of history.entries()){
        if(i)await d.getByText(es?'Anterior':'Older',{exact:true}).click();
        const text=await d.innerText();
        assert.ok(text.includes(release.version));
        if(release.client_version)assert.ok(text.includes(release.client_version));
        for(const note of release.notes){
          const content=es&&note.es||note;
          for(const field of ['title','body','action','restriction','migration','deadline']){
            if(content[field])assert.ok(text.includes(content[field]));
          }
        }
      }
      const picture=await p.screenshot();
      // Reopen in the same frame, before the browser delivers the old close.
      await d.evaluate(dialog=>new Promise(resolve=>{
        dialog.addEventListener("close",()=>resolve(),{once:true});
        dialog.close();
        dialog.getRootNode().querySelector("button.version").click();
      }));
      assert.ok((await d.innerText()).includes(version));
      await p.keyboard.press("Escape");
      assert.equal(await d.isVisible(),false);
      await button.click();
      await d.waitFor();
      assert.ok((await d.innerText()).includes(version));
      await p.keyboard.press("Escape");
      assert.equal(await d.isVisible(),false);
      evidence.push({width,locale,colorScheme,es,version,versionPaint,themeChecks,journey,browsed:history.length,offline:true,
                     screenshot:createHash('sha256').update(picture).digest('hex')});
      await c.close();
    }
    process.stdout.write(JSON.stringify({browser:browser.version(),evidence}));
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
