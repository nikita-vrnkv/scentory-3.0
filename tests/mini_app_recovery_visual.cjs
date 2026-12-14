"use strict";
const {chromium}=require('playwright'),{spawn}=require('node:child_process');
const {createInterface}=require('node:readline'),fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const args=process.argv.slice(2),option=(name,fallback)=>args.includes(name)?args[args.indexOf(name)+1]:fallback;
const output=path.resolve(option('--output','docs/screenshots/stock-06'));fs.mkdirSync(output,{recursive:true});
const results=[];let browser;
async function settled(page){await page.locator('#content[aria-busy="false"]').waitFor({state:'attached'});}
async function shot(page,width,state){
  const size=await page.evaluate(()=>({viewport:innerWidth,content:document.documentElement.scrollWidth}));
  assert(size.content<=size.viewport,`${width}/${state}: overflow`);
  const file=`${width}-${state}.png`;await page.screenshot({path:path.join(output,file),fullPage:true});
  results.push({width,state,file,...size});
}
(async()=>{
  browser=await chromium.launch({headless:true,executablePath:option('--browser',undefined)});
  for(const width of [360,390]){
    const fixture=spawn(option('--python','.venv/Scripts/python.exe'),['tests/recovery_visual_server.py'],{stdio:['pipe','pipe','inherit'],windowsHide:true});
    const lines=createInterface({input:fixture.stdout})[Symbol.asyncIterator](),exit=new Promise(resolve=>fixture.on('exit',resolve));
    let context;
    try{
      const config=JSON.parse((await lines.next()).value);let mode='normal',unblock;
      context=await browser.newContext({viewport:{width,height:844},isMobile:true,hasTouch:true,locale:'ru-RU',timezoneId:'Europe/Moscow'});
      await context.route('**/*',async route=>{
        const url=new URL(route.request().url());
        if(url.origin===new URL(config.url).origin){
          if(url.pathname==='/api/refund-problems'){
            if(mode==='loading')await new Promise(resolve=>{unblock=resolve;});
            if(mode==='network')return route.abort();
            if(mode==='expired')return route.fulfill({status:401,contentType:'application/json',body:'{"error":"expired"}'});
          }
          return route.continue();
        }
        if(url.hostname==='telegram.org')return route.fulfill({contentType:'text/javascript',body:''});
        return route.abort();
      });
      await context.addInitScript(data=>{window.Telegram={WebApp:{initData:data,ready(){},expand(){}}};},config.initData);
      const page=await context.newPage(),errors=[];page.on('pageerror',e=>errors.push(e.message));
      await page.goto(config.url);await settled(page);mode='loading';await page.locator('[data-tab="refund-problems"]').click();
      await page.getByText('Загружаем данные…',{exact:true}).waitFor();await shot(page,width,'loading');
      mode='normal';unblock();await settled(page);
      const text=await page.locator('#content').innerText();
      assert.match(text,/Возврат продажи/);assert.match(text,/Попыток сверки: 1/);assert.match(text,/Следующая попытка/);
      await shot(page,width,'problems');
      await page.locator(`[data-order="${config.order_id}"]`).click();await settled(page);
      assert.equal(await page.locator('#request-refund').count(),0);assert.match(await page.locator('#content').innerText(),/Попыток сверки: 1/);
      await shot(page,width,'safe-reconcile');await page.locator('#back').click();await settled(page);
      mode='network';await page.locator('#refresh').click();await settled(page);
      assert.match(await page.locator('#status').innerText(),/Проверьте соединение/);await shot(page,width,'network');
      mode='expired';await page.locator('#refresh').click();await settled(page);
      assert.match(await page.locator('#status').innerText(),/Срок авторизации истёк/);assert.equal(await page.locator('#content').innerText(),'');
      await shot(page,width,'expired');
      fixture.stdin.write('resolve\n');await lines.next();mode='normal';await page.locator('#refresh').click();await settled(page);
      assert.match(await page.locator('#content').innerText(),/Проблемных платежей и незавершённых возвратов нет/);await shot(page,width,'empty');
      assert.deepEqual(errors,[]);
    }finally{
      if(context)await context.close();fixture.stdin.end();
      const code=await exit;assert.equal(code,0);
    }
  }
  fs.writeFileSync(path.join(output,'results.json'),JSON.stringify({method:'Real signed HTTP, isolated SQLite, YooKassa transport replacement, Edge',results},null,2)+'\n');
  console.log('Recovery Mini App: 360/390 loading/problems/safe-reconcile/network/expired/empty; no overflow or JS errors: OK');
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{if(browser)await browser.close();});
