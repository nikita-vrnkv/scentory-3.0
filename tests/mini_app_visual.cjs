"use strict";
// Optional QA tool; production has no Node dependency or browser auth bypass.
const {chromium} = require("playwright");
const {spawn} = require("node:child_process");
const {createInterface} = require("node:readline");
const fs = require("node:fs");
const path = require("node:path");
const assert = require("node:assert/strict");
const args = process.argv.slice(2);
const option = (name, fallback) => args.includes(name) ? args[args.indexOf(name)+1] : fallback;
const executablePath = option("--browser", undefined);
const output = path.resolve(option("--output", "docs/screenshots/07"));
fs.mkdirSync(output, {recursive:true});
const fixture = spawn(option("--python", ".venv/Scripts/python.exe"), ["tests/visual_server.py"],
  {stdio:["pipe","pipe","inherit"], windowsHide:true});
const fixtureExit = new Promise(resolve=>fixture.on("exit",resolve));
const lines = createInterface({input:fixture.stdout})[Symbol.asyncIterator]();
let browser;
const results = [];
async function nextLine() {
  const timer = setTimeout(() => fixture.kill(), 30000);
  try { const line = await lines.next(); assert(!line.done,"Fixture exited early"); return JSON.parse(line.value); }
  finally { clearTimeout(timer); }
}
async function settled(page) {
  await page.locator('#content[aria-busy="false"]').waitFor({state:"attached"});
}
async function screenshot(page,width,name) {
  await page.evaluate(() => document.fonts.ready);
  const sizes = await page.evaluate(() => ({viewport:innerWidth,content:document.documentElement.scrollWidth}));
  assert(sizes.content <= sizes.viewport, `${width}/${name}: horizontal overflow ${sizes.content}`);
  const file = `${width}-${name}.png`;
  await page.screenshot({path:path.join(output,file),fullPage:true});
  results.push({width,state:name,file,...sizes});
}
async function run() {
  const config = await nextLine();
  browser = await chromium.launch({headless:true,...(executablePath ? {executablePath} : {})});
  const pages = [];
  for (const width of [360,390]) {
    const context = await browser.newContext({viewport:{width,height:844},deviceScaleFactor:1,
      isMobile:true,hasTouch:true,locale:"ru-RU",timezoneId:"Europe/Moscow"});
    // Every profile is new, with no user data or browser/CDP attachment.
    await context.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.origin === new URL(config.url).origin) return route.continue();
      if (url.hostname === "telegram.org") return route.fulfill({contentType:"text/javascript",body:""});
      return route.abort();
    });
    await context.addInitScript(initData => {window.Telegram={WebApp:{initData,ready(){},expand(){}}};},config.initData);
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror",error => errors.push(error.message));
    await page.clock.setFixedTime(new Date("2026-10-16T12:00:00Z"));
    await page.goto(config.url);await settled(page);
    await screenshot(page,width,"empty-summary");
    await page.locator('[data-tab="orders"]').click();await settled(page);
    assert.match(await page.locator("#content").innerText(),/Заказов.*пока нет/);
    await screenshot(page,width,"empty-orders");
    pages.push({page,context,width,errors});
  }
  fixture.stdin.write("seed\n");assert((await nextLine()).seeded);
  for (const {page,context,width,errors} of pages) {
    await page.locator('[data-tab="summary"]').click();await settled(page);
    assert.match(await page.locator("#content").innerText(),/15\s*350/);
    await screenshot(page,width,"summary");
    await page.locator('[data-tab="orders"]').click();await settled(page);
    await screenshot(page,width,"orders");
    await page.locator('[data-order="2"]').click();await settled(page);
    assert.match(await page.locator("#content").innerText(),/Maison Francis Kurkdjian Baccarat Rouge 540 EDP/);
    await screenshot(page,width,"long-order");
    await page.locator("#back").click();await settled(page);
    await page.locator('[data-order="1"]').click();await settled(page);
    assert.match(await page.locator("#content").innerText(),/Возврат обрабатывается/);
    await screenshot(page,width,"refund-pending");
    await page.locator('[data-tab="operations"]').click();await settled(page);
    assert.equal(await page.locator("#filter-title").innerText(),"Тип операции");
    await screenshot(page,width,"operations");
    await page.locator('[data-expense="1"]').click();await settled(page);
    assert.match(await page.locator("#content").innerText(),/Заменённая/);
    await screenshot(page,width,"expense-history-edit");
    await page.locator('[data-tab="summary"]').click();await settled(page);
    await page.locator("#expense-panel summary").click();
    await page.locator("#expense-amount").fill("100,00");
    await page.locator("#expense-description").fill("Упаковка и открытка для заказа Dior");
    await screenshot(page,width,"expense-form");
    let releaseRequest;
    const blocked = new Promise(resolve=>{releaseRequest=resolve;});
    let requestStarted;
    const started = new Promise(resolve=>{requestStarted=resolve;});
    await context.route("**/api/**",async route=>{requestStarted();await blocked;await route.continue();});
    await page.locator("#refresh").click();await started;
    assert.match(await page.locator("#status").innerText(),/Загружаем данные/);
    await screenshot(page,width,"loading");
    releaseRequest();await settled(page);
    await context.unroute("**/api/**");
    // Deliberate network loss is a transport fault, not a fake production success.
    await context.route("**/api/**",route=>route.abort("internetdisconnected"));
    await page.locator("#refresh").click();await settled(page);
    assert.match(await page.locator("#status").innerText(),/Проверьте соединение/);
    await screenshot(page,width,"network-error");
    await context.unroute("**/api/**");
    await page.evaluate(expired=>{window.Telegram.WebApp.initData=expired;},config.expired);
    await page.locator("#refresh").click();await settled(page);
    assert.match(await page.locator("#status").innerText(),/Срок авторизации истёк/);
    assert.equal(await page.locator("#content").innerText(),"");
    await screenshot(page,width,"expired");
    assert.deepEqual(errors,[],"Browser JavaScript errors");
    await context.close();
  }
  fs.writeFileSync(path.join(output,"results.json"),JSON.stringify({
    method:"Headless Chromium; isolated contexts; temporary SQLite; real HTTP/dispatcher; synthetic signed Telegram SDK; fake external transports",
    results},null,2)+"\n");
  console.log(`Mobile QA passed: ${results.length} screenshots, widths 360/390, no horizontal overflow or JavaScript errors.`);
}
run().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{
  if(browser) await browser.close();
  fixture.stdin.end();
  const timer=setTimeout(()=>fixture.kill(),10000);
  const code=await fixtureExit;clearTimeout(timer);
  if(code!==0) process.exitCode=1;
});
