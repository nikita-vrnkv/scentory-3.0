"use strict";
// Optional mobile QA of the real inventory client and isolated HTTP fixture.
const {chromium}=require("playwright"),{spawn}=require("node:child_process");
const {createInterface}=require("node:readline"),fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
const args=process.argv.slice(2),option=(name,fallback)=>args.includes(name)?args[args.indexOf(name)+1]:fallback;
const output=path.resolve(option("--output","docs/screenshots/stock-01"));fs.mkdirSync(output,{recursive:true});
const fixture=spawn(option("--python",".venv/Scripts/python.exe"),["tests/visual_server.py"],{stdio:["pipe","pipe","inherit"],windowsHide:true});
const lines=createInterface({input:fixture.stdout})[Symbol.asyncIterator](),exit=new Promise(resolve=>fixture.on("exit",resolve));
const results=[];let browser;
async function settled(page){await page.locator('#content[aria-busy="false"]').waitFor({state:"attached"});}
async function shot(page,width,state){
  const size=await page.evaluate(()=>({viewport:innerWidth,content:document.documentElement.scrollWidth}));
  assert(size.content<=size.viewport,`${width}/${state}: overflow`);
  const file=`${width}-${state}.png`;await page.screenshot({path:path.join(output,file),fullPage:true});
  results.push({width,state,file,...size});
}
(async()=>{
  const config=JSON.parse((await lines.next()).value);
  const executablePath=option("--browser",undefined);
  browser=await chromium.launch({headless:true,...(executablePath?{executablePath}:{})});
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
    assert.match(await page.locator("#content").innerText(),/Доступно/);
    await page.locator("#inventory-product").selectOption("1");await page.locator("#inventory-quantity").fill("10");
    await shot(page,width,"inventory-form");
    await page.locator("#inventory-save").click();
    await page.waitForFunction(()=>document.getElementById("inventory-status").textContent.includes("записано"));await settled(page);
    assert.match(await page.locator("#content").innerText(),/Автор: 202/);
    assert.equal(await page.locator(".stock-counts").first().innerText(),`На складе\n${width===360?10:20}\nВ резерве\n0\nДоступно\n${width===360?10:20}`);
    await shot(page,width,"inventory-saved");
    await context.route("**/api/**",route=>route.abort("internetdisconnected"));
    await page.locator("#refresh").click();await settled(page);
    assert.match(await page.locator("#status").innerText(),/Проверьте соединение/);await shot(page,width,"inventory-network");
    await context.unroute("**/api/**");await page.evaluate(data=>{window.Telegram.WebApp.initData=data;},config.expired);
    await page.locator("#refresh").click();await settled(page);
    assert.match(await page.locator("#status").innerText(),/Срок авторизации истёк/);
    assert.equal(await page.locator("#content").innerText(),"");await shot(page,width,"inventory-expired");
    assert.deepEqual(errors,[]);await context.close();
  }
  fs.writeFileSync(path.join(output,"results.json"),JSON.stringify({method:"Isolated SQLite and real HTTP; synthetic Telegram SDK; headless browser",results},null,2)+"\n");
  console.log(`Inventory mobile QA: ${results.length} screenshots, widths 360/390, no overflow or JavaScript errors.`);
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();fixture.stdin.end();
  const timer=setTimeout(()=>fixture.kill(),10000);const code=await exit;clearTimeout(timer);if(code!==0)process.exitCode=1;
});
