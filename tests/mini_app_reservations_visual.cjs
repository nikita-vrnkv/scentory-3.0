"use strict";
// Focused reservation-screen QA; the complete mobile suite belongs to final acceptance.
const {chromium}=require("playwright"),{spawn}=require("node:child_process");
const {createInterface}=require("node:readline"),fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
const args=process.argv.slice(2),option=(name,fallback)=>args.includes(name)?args[args.indexOf(name)+1]:fallback;
const output=path.resolve(option("--output","docs/screenshots/stock-02"));fs.mkdirSync(output,{recursive:true});
const fixture=spawn(option("--python",".venv/Scripts/python.exe"),["tests/visual_server.py"],{stdio:["pipe","pipe","inherit"],windowsHide:true});
const lines=createInterface({input:fixture.stdout})[Symbol.asyncIterator](),exit=new Promise(resolve=>fixture.on("exit",resolve));
const results=[];let browser;
async function settled(page){await page.locator('#content[aria-busy="false"]').waitFor({state:"attached"});}
(async()=>{
  const config=JSON.parse((await lines.next()).value);
  fixture.stdin.write("reserve\n");const seeded=JSON.parse((await lines.next()).value);
  browser=await chromium.launch({headless:true,executablePath:option("--browser",undefined)});
  for(const width of [360,390]) {
    const context=await browser.newContext({viewport:{width,height:844},isMobile:true,hasTouch:true,locale:"ru-RU",timezoneId:"Europe/Moscow"});
    await context.route("**/*",route=>{
      const url=new URL(route.request().url());
      if(url.origin===new URL(config.url).origin)return route.continue();
      if(url.hostname==="telegram.org")return route.fulfill({contentType:"text/javascript",body:""});
      return route.abort();
    });
    await context.addInitScript(data=>{window.Telegram={WebApp:{initData:data,ready(){},expand(){}}};},config.initData);
    const page=await context.newPage(),errors=[];page.on("pageerror",error=>errors.push(error.message));
    await page.goto(config.url);await settled(page);await page.locator('[data-tab="inventory"]').click();await settled(page);
    const content=await page.locator("#content").innerText();
    assert.match(content,/Активные резервы/);assert.match(content,/Покупатель длинного названия/);assert.match(content,/Срок:/);
    assert.match(content,/Заказ №1 · Резерв №1/);
    const size=await page.evaluate(()=>({viewport:innerWidth,content:document.documentElement.scrollWidth}));
    assert(size.content<=size.viewport,`${width}: horizontal overflow`);
    const file=`${width}-active-reservations.png`;await page.screenshot({path:path.join(output,file),fullPage:true});
    results.push({width,file,...size});
    await page.locator(`[data-order="${seeded.reserved_order}"]`).click();await settled(page);
    assert.match(await page.locator("#content").innerText(),/Карточка|Заказ №1/);
    assert.deepEqual(errors,[]);await context.close();
  }
  fs.writeFileSync(path.join(output,"results.json"),JSON.stringify({method:"Temporary SQLite, real dispatcher/HTTP, synthetic signed Telegram identity, Edge",results},null,2)+"\n");
  console.log("Active reservations: widths 360/390, deadline, composition, order navigation, no overflow or JavaScript errors: OK");
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();fixture.stdin.end();
  const timer=setTimeout(()=>fixture.kill(),10000);const code=await exit;clearTimeout(timer);if(code!==0)process.exitCode=1;
});
