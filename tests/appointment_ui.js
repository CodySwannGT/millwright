// A decision belongs to the displayed offer, even when the next offer has the same time.
const assert = require("node:assert/strict");
const {chromium} = require("playwright");
const {port,channel} = JSON.parse(require("node:fs").readFileSync(0));
const env=process.platform==="linux" ? {...process.env,DBUS_SESSION_BUS_ADDRESS:"disabled:",DBUS_SYSTEM_BUS_ADDRESS:"disabled:",VK_ICD_FILENAMES:"/nonexistent"} : process.env; // See engine/delivery_ui.js.
const origin = "http://127.0.0.1:" + port;
const api = origin + "/api/booking";
const button = (page,name) => page.getByRole("button",{name,exact:true});

(async () => {
  const browser = await chromium.launch({
    ...(channel === "chrome" ? {channel} : {}), env, chromiumSandbox:true,
    args:["--disable-background-networking","--host-resolver-rules=MAP * ~NOTFOUND",
          "--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]
  });
  const observed = [], errors = [], calls = [];
  try {
    const context = await browser.newContext({serviceWorkers:"block",acceptDownloads:false});
    context.setDefaultTimeout(5000);
    context.on("weberror",e => errors.push(e.error().message));
    await context.route("**/*",async route => {
      const req = route.request();
      if (req.url() === origin+"/millwright.js") return route.fulfill({contentType:"text/javascript",body:""});
      if (![origin+"/",api].includes(req.url())) return route.abort();
      const response = await route.fetch({maxRedirects:0,timeout:4000});
      if (req.url() === api) {
        const data = req.postDataJSON();
        calls.push([data.action,data.slot,data.generation,response.status()]);
        // Lose the acknowledgement after the service has accepted the 9:00 offer.
        if (data.action === "accept" && data.slot === 9) return route.abort();
      }
      return route.fulfill({response});
    });
    const a = await context.newPage(), b = await context.newPage();
    const open = async () => {
      await button(a,"Join waitlist").click();
      await button(a,"Simulate earlier opening").click();
      await button(a,"Decline").waitFor();
    };
    await a.goto(origin+"/");
    await open();
    for (const [i,choice] of ["Accept","Decline"].entries()) {
      await b.goto(origin+"/");
      await button(b,choice).waitFor();
      await button(a,"Decline").click();
      await open();
      const start = calls.length;
      await button(b,choice).click();
      await b.getByText(/Review the latest details.*10:00/).waitFor();
      assert.equal(await b.locator("#slot").innerText(),"14:00");
      assert.deepEqual(calls.slice(start),[[choice.toLowerCase(),10,i+1,400],["status",undefined,undefined,200]]);
      observed.push(choice.toLowerCase());
    }
    await button(a,"Decline").click();
    await button(a,"Join waitlist").click();
    await button(a,"Simulate earlier opening").waitFor();
    const offered = await context.request.post(api,{data:{id:"guest",action:"offer",slot:9}});
    assert.equal(offered.status(),200);
    await a.reload();
    await a.getByText(/at 9:00 is available/).waitFor();
    const start = calls.length;
    await button(a,"Accept").click();
    await button(a,"Refresh appointment").click();
    await a.getByText("Your appointment is confirmed.",{exact:true}).waitFor();
    assert.equal(await a.locator("#slot").innerText(),"9:00");
    assert.deepEqual(calls.slice(start),[["accept",9,4,200],["status",undefined,undefined,200]]);
    assert.deepEqual(errors,[]);
    observed.push("refresh");
  } finally {
    await browser.close();
  }
  process.stdout.write(JSON.stringify(observed));
})().catch(e => { console.error(e); process.exitCode = 1; });
