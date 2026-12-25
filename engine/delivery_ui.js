// Supply captured responses from the isolated running build to a clean browser.
const {chromium}=require("playwright");
const assert=require("node:assert/strict");
const {createHash}=require("node:crypto");
const read=require("node:fs").readFileSync;
const {html,script,history,design,container,scenario,channel}=JSON.parse(read(0));
(async()=>{
  const browser=await chromium.launch({
    ...(channel === "chrome" ? {channel} : {}),
    chromiumSandbox:true,
    args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND',
          '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']
  });
  const evidence=[];
  try{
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
      evidence.push({width,locale,colorScheme,es,version,themeChecks,journey,browsed:history.length,offline:true,
                     screenshot:createHash('sha256').update(picture).digest('hex')});
      await c.close();
    }
    process.stdout.write(JSON.stringify({browser:browser.version(),evidence}));
  }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
