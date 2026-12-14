"use strict";
// Point QA for the new cancellation controls/states, real signed HTTP + isolated SQLite.
const {chromium}=require("playwright"),{spawn}=require("node:child_process");
const {createInterface}=require("node:readline"),fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
const args=process.argv.slice(2),option=(name,fallback)=>args.includes(name)?args[args.indexOf(name)+1]:fallback;
const output=path.resolve(option("--output","docs/screenshots/stock-04"));fs.mkdirSync(output,{recursive:true});
const results=[];let browser;
async function settled(page){await page.locator('#content[aria-busy="false"]').waitFor({state:"attached"});}
async function shot(page,width,state){
  const size=await page.evaluate(()=>({viewport:innerWidth,content:document.documentElement.scrollWidth}));
  assert(size.content<=size.viewport,`${width}/${state}: overflow`);
  const file=`${width}-${state}.png`;await page.screenshot({path:path.join(output,file),fullPage:true});
  results.push({width,state,file,...size});
}
(async()=>{
  browser=await chromium.launch({headless:true,executablePath:option("--browser",undefined)});
  for(const width of [360,390]) {
    const fixture=spawn(option("--python",".venv/Scripts/python.exe"),["tests/release_visual_server.py"],{stdio:["pipe","pipe","inherit"],windowsHide:true});
    const lines=createInterface({input:fixture.stdout})[Symbol.asyncIterator](),exit=new Promise(resolve=>fixture.on("exit",resolve));
    let context;
    try {
      const config=JSON.parse((await lines.next()).value);
      context=await browser.newContext({viewport:{width,height:844},isMobile:true,hasTouch:true,locale:"ru-RU",timezoneId:"Europe/Moscow"});
      await context.route("**/*",route=>{
        const url=new URL(route.request().url());
        if(url.origin===new URL(config.url).origin)return route.continue();
        if(url.hostname==="telegram.org")return route.fulfill({contentType:"text/javascript",body:""});
        return route.abort();
      });
      await context.addInitScript(data=>{window.Telegram={WebApp:{initData:data,ready(){},expand(){}}};},config.initData);
      const page=await context.newPage(),errors=[];page.on("pageerror",error=>errors.push(error.message));
      await page.goto(config.url);await settled(page);await page.locator('[data-tab="orders"]').click();await settled(page);
      await page.locator(`[data-order="${config.order_id}"]`).click();await settled(page);
      await page.locator('#cancel-order').click();
      assert.match(await page.locator("#content").innerText(),/Освободить весь резерв/);
      await shot(page,width,"cancel-confirm");
      // Capture an active GET during the pending POST, then lose the committed POST response.
      let releasePost,postStarted,releaseOldGet,oldGetReady;
      const postGate=new Promise(r=>{releasePost=r;}),started=new Promise(r=>{postStarted=r;});
      const oldGetGate=new Promise(r=>{releaseOldGet=r;}),captured=new Promise(r=>{oldGetReady=r;});
      await page.route(`**/api/orders/${config.order_id}/cancel`,async route=>{
        postStarted();await postGate;await route.fetch();await route.abort();
      });
      await page.locator('#confirm-cancel').click();
      await started;let holdGet=true;
      await page.route(`**/api/orders/${config.order_id}`,async route=>{
        if(!holdGet)return route.continue();holdGet=false;
        const response=await route.fetch();oldGetReady();await oldGetGate;await route.fulfill({response});
      });
      await page.locator('#refresh').click();await captured;
      await shot(page,width,"cancel-pending-refresh");releasePost();
      await page.locator('#content').filter({hasText:"Заказ отменён. Резерв освобождён"}).waitFor();
      releaseOldGet();await settled(page);
      assert.match(await page.locator("#content").innerText(),/Заказ отменён. Резерв освобождён/);
      assert.equal(await page.locator('#cancel-order').count(),0);
      await shot(page,width,"cancelled");
      await page.locator('[data-tab="inventory"]').click();await settled(page);
      const text=await page.locator("#content").innerText();
      assert.match(text,/Активных резервов нет/);assert.match(text,/Причина: Отмена менеджером/);
      await shot(page,width,"release-journal");
      assert.deepEqual(errors,[]);
    } finally {
      if(context)await context.close();fixture.stdin.end();
      const timer=setTimeout(()=>fixture.kill(),10000);const code=await exit;clearTimeout(timer);assert.equal(code,0);
    }
  }
  fs.writeFileSync(path.join(output,"results.json"),JSON.stringify({method:"Temporary SQLite, signed HTTP, actual Mini App in Edge",results},null,2)+"\n");
  console.log("Cancellation 360/390: pending refresh, lost response, confirmed reconciliation and release journal: OK");
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{if(browser)await browser.close();});
