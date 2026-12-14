"use strict";
// Only the new conflict/refund states, using signed HTTP and an isolated fixture.
const {chromium}=require("playwright"),{spawn}=require("node:child_process");
const {createInterface}=require("node:readline"),fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
const args=process.argv.slice(2),option=(name,fallback)=>args.includes(name)?args[args.indexOf(name)+1]:fallback;
const output=path.resolve(option("--output","docs/screenshots/stock-03"));fs.mkdirSync(output,{recursive:true});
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
    const fixture=spawn(option("--python",".venv/Scripts/python.exe"),["tests/payment_visual_server.py"],{stdio:["pipe","pipe","inherit"],windowsHide:true});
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
      let text=await page.locator("#content").innerText();
      assert.match(text,/Конфликт оплаты/);assert.match(text,/настройки API/);
      assert.match(text,/Себестоимость не признана/);assert.match(text,/очень длинным названием/);
      await shot(page,width,"queued");
      for(const state of ["pending","error","succeeded"]) {
        fixture.stdin.write(state+"\n");await lines.next();
        await page.locator("#refresh").click();await settled(page);
        text=await page.locator("#content").innerText();
        assert.match(text,/Продажа не принята/);
        assert.match(text,state==="pending"?/Возврат обрабатывается/:state==="error"?/Исход возврата неизвестен/:/Полный возврат подтверждён/);
        await shot(page,width,state);
      }
      await page.locator('#back').click();await settled(page);
      text=await page.locator("#content").innerText();
      assert.match(text,/Полный возврат подтверждён/);
      assert.ok(!text.includes("оформляется возврат"));
      await shot(page,width,"refunded-list");
      assert.deepEqual(errors,[]);
    } finally {
      if(context)await context.close();fixture.stdin.end();
      const timer=setTimeout(()=>fixture.kill(),10000);const code=await exit;clearTimeout(timer);assert.equal(code,0);
    }
  }
  fs.writeFileSync(path.join(output,"results.json"),JSON.stringify({method:"Temporary SQLite, signed HTTP, real Telegram dispatcher, real YooKassa client with fake HTTP transport, Edge",results},null,2)+"\n");
  console.log("Payment conflict: 360/390, queued/pending/unknown/confirmed, long title, no overflow or JavaScript errors: OK");
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{if(browser)await browser.close();});
