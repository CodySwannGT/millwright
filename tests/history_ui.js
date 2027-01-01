// Serve only in-memory fixtures. Hold the response until the reader has made a choice.
'use strict';
const assert=require('node:assert/strict');
const {readFileSync}=require('node:fs');
const {chromium}=require('playwright');
const env=process.platform==='linux' ? {...process.env,DBUS_SESSION_BUS_ADDRESS:'disabled:',DBUS_SYSTEM_BUS_ADDRESS:'disabled:',VK_ICD_FILENAMES:'/nonexistent'} : process.env; // See engine/delivery_ui.js.
const {channel}=JSON.parse(readFileSync(0,'utf8'));
const source=readFileSync('engine/delivery_history.js','utf8');
const origin='https://history.invalid';
function release(version,title,es){
  return {version,date:'2026-08-24',notes:[{title,body:'Now available',restriction:'Members only',
    es:{title:es,body:'Ya disponible',restriction:'Solo para miembros'}}]};
}
const shared=release('1.1.0','Original','Inicial');
const mixed={...shared,notes:[...shared.notes,{title:'English only',body:'Not translated',action:'Check eligibility'}]};
const second=release('1.2.0','Second','Segunda');
const third=release('1.3.0','Third','Tercera');
const updated=release('1.2.0','Corrected','Corregida');
const service={...release('1.4.0','Service','Servicio'),client_version:'1.3.0'};

async function reader(browser,history,width,locale){
  const es=locale==='es-ES';
  const context=await browser.newContext({viewport:{width,height:660},locale,serviceWorkers:'block',
    acceptDownloads:false});
  context.setDefaultTimeout(4000);
  const script=source.replace('__MW_HISTORY__',()=>JSON.stringify(history));
  let respond,requested;
  await context.route('**/*',async route=>{
    const url=route.request().url();
    if(url===origin+'/')return route.fulfill({contentType:'text/html',
      body:`<!doctype html><html lang="${es?'en':'es'}"><meta charset="utf-8"><body><script src="/millwright.js"></script>`});
    if(url===origin+'/millwright.js')return route.fulfill({contentType:'text/javascript',body:script});
    if(url!==origin+'/notes.json')return route.abort();
    assert.equal(route.request().headers().cookie,undefined);
    const payload=await new Promise(resolve=>{respond=resolve;requested()});
    return payload ? route.fulfill({json:{schema:1,history:payload}}) : route.abort('internetdisconnected');
  });
  const page=await context.newPage();
  // A held fixture must not time out while the test runner is waiting for CPU.
  // Advance the page's five-second deadline explicitly in deadline().
  await page.clock.install({time:new Date('2026-01-01T00:00:00Z')});
  await page.goto(origin+'/');
  await page.clock.pauseAt(new Date('2026-01-01T00:05:00Z'));
  const label=es?'Versión ':'Version ';
  const version=history[0].version;
  const badge=page.getByRole('button',{name:label+version+(es?', ver novedades':', view release notes'),exact:true});
  const dialog=page.getByRole('dialog',{name:es?'Historial de versiones':'Release history'});
  const text=value=>dialog.getByText(value,{exact:true}).waitFor();
  const button=value=>dialog.getByRole('button',{name:value,exact:true});
  async function enter(target){
    await target.focus();
    await page.keyboard.press('Enter');
  }
  async function open(){
    const request=new Promise(resolve=>{requested=resolve});
    await enter(badge);
    await Promise.race([request,page.waitForTimeout(3500).then(()=>{throw Error('No feed request')})]);
    await text(label+version);
    assert.equal(await page.locator('button.version').innerText(),'v'+version);
  }
  async function offline(){
    await context.setOffline(true);
    await open();
    respond(null);
    await text(es?'Sin conexión. Se muestran las notas incluidas.':'Live updates unavailable. Showing bundled notes.');
    await text(es?'Solo para miembros':'Members only');
    await text('2026-08-24');
    assert.ok(await dialog.evaluate(d=>d.scrollWidth<=d.clientWidth));
    const older=button(es?'Anterior':'Older');
    const newer=button(es?'Siguiente':'Newer');
    const lang=es?'es':'en';
    for(const target of [badge,dialog,older,dialog.locator('h3'),dialog.locator('[role=status]').first()]){
      assert.ok(await target.evaluate((n,l)=>n.matches(':lang('+l+')'),lang));
    }
    await enter(older);
    await text(label+history[1].version);
    await text(es?'Inicial':'Second');
    if(es){
      for(const value of ['English only','Not translated','Check eligibility']){
        assert.ok(await dialog.getByText(value,{exact:true}).evaluate(n=>n.matches(':lang(en)')));
      }
      assert.ok(await dialog.getByText('Inicial').evaluate(n=>n.matches(':lang(es)')));
    }
    // Reverse direction at each end without refocusing a control from the test.
    for(let i=2;i<history.length;i++){
      await page.keyboard.press('Enter');
      await text(label+history[i].version);
    }
    assert.ok(await newer.evaluate(n=>n.matches(':enabled:focus-visible')));
    for(let i=history.length-2;i>=0;i--){
      await page.keyboard.press('Enter');
      await text(label+history[i].version);
    }
    assert.ok(await older.evaluate(n=>n.matches(':enabled:focus-visible')));
    await page.keyboard.press('Escape');
    await dialog.waitFor({state:'hidden'});
    assert.ok(await badge.evaluate(b=>b.matches(':focus')));
    await context.setOffline(false);
    return [version,width,locale];
  }
  return {page,dialog,open,text,enter,button,offline,reply:entries=>respond(entries)};
}

async function deadline({page,dialog,open,text,button,enter,reply}){
  const notice='Live updates unavailable. Showing bundled notes.';
  await open();
  await enter(button('Older'));
  await text('Second');
  await page.clock.runFor(4999);
  assert.equal(await dialog.getByText(notice,{exact:true}).count(),0);
  const aborted=page.waitForEvent('requestfailed',request=>request.url()===origin+'/notes.json');
  await page.clock.runFor(1);
  await text(notice);
  reply([service,third,updated,shared]);
  await aborted;
  await text('Second');
  assert.equal(await dialog.getByText('Corrected',{exact:true}).count(),0);
  await page.keyboard.press('Escape');
  await dialog.waitFor({state:'hidden'});
}

async function refresh(reader){
  const {page,dialog,open,text,button,enter,reply}=reader;
  const live=[service,third,updated,shared];
  for(const [initial,expected] of [['Older','Close'],['Copy version','Copy version']]){
    await open();
    await button(initial).focus();
    reply([third]);
    await dialog.getByRole('button',{name:'Older',disabled:true}).waitFor();
    assert.ok(await button(expected).evaluate(n=>n.matches(':focus')));
    await page.keyboard.press('Escape');
    await dialog.waitFor({state:'hidden'});
  }
  await open();
  await enter(button('Older'));
  await text('Second');
  reply(live);
  await text('Corrected');
  await text('Version 1.2.0');
  for(const version of ['1.3.0','1.4.0']){
    await enter(button('Newer'));
    await text('Version '+version);
  }
  await text('Service update · Client 1.3.0');
  assert.ok(await button('Newer').isDisabled());
  assert.equal(await page.locator('button.version').innerText(),'v1.3.0');
  await page.keyboard.press('Escape');
  for(const feed of [[{...third,client_version:'7.0.0'}],[third,third],[third,shared],
    [third,{...updated,notes:[{...updated.notes[0],es:{title:'Falta',body:'Falta'}}]}]]){
    await open();
    await enter(button('Older'));
    reply(feed);
    await text('Live updates unavailable. Showing bundled notes.');
    await text('Second');
    await page.keyboard.press('Escape');
  }
  await open();
  reply([service,{...third,notes:[...third.notes,release('1.3.0','Pilot only','Piloto').notes[0]]},second,shared]);
  await text('Version 1.4.0');
  await enter(button('Older'));
  await text('Pilot only');
  await page.evaluate(()=>window.dispatchEvent(new Event('millwright-audience-change')));
  await dialog.waitFor({state:'hidden'});
  assert.equal(await page.locator('dialog section').textContent(),'');
}

async function clipboard({page,open,button,enter,text,reply,dialog}){
  await page.evaluate(()=>Object.defineProperty(navigator,'clipboard',{value:{
    writeText:value=>new Promise((resolve,reject)=>{window.finish=ok=>ok?resolve(value):reject(Error())})
  }}));
  await open();
  await enter(button('Copy version'));
  reply([service,third,updated,shared]);
  await text('Version 1.3.0');
  await dialog.getByRole('button',{name:'Newer',disabled:false}).waitFor();
  await enter(button('Older'));
  await text('Corrected');
  await page.evaluate(()=>window.finish(true));
  assert.ok(!(await dialog.innerText()).includes('Copied version'));
  for(let i=0;i<2;i++){
    await enter(button('Copy version'));
    await page.evaluate(()=>window.finish(false));
    assert.equal(await dialog.getByRole('textbox').inputValue(),'1.2.0');
  }
  await enter(button('Copy version'));
  await page.keyboard.press('Escape');
  await open();
  reply([third,second,shared]);
  await page.evaluate(()=>window.finish(false));
  assert.equal(await dialog.getByRole('textbox').count(),0);
}

(async()=>{
  const browser=await chromium.launch({...(channel==='chrome'?{channel}:{}),env,chromiumSandbox:true,
    args:['--disable-background-networking','--host-resolver-rules=MAP * ~NOTFOUND',
      '--force-webrtc-ip-handling-policy=disable_non_proxied_udp']});
  try{
    const en=await reader(browser,[third,second,shared],1220,'en-US');
    const es=await reader(browser,[second,mixed],320,'es-ES');
    const offline=await Promise.all([en.offline(),es.offline()]);
    await deadline(en);
    await refresh(en);
    await clipboard(en);
    process.stdout.write(JSON.stringify(offline));
  }finally{await browser.close()}
})().catch(error=>{console.error(error);process.exitCode=1});
