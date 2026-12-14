"use strict";
// Actual client: list states, safe GET reconciliation, loading, paging, network and auth.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const settle=()=>new Promise(resolve=>setImmediate(resolve));
class Element {
  constructor(id='',dataset={}){Object.assign(this,{id,dataset,value:'',innerHTML:'',textContent:'',events:{}});}
  addEventListener(name,fn){this.events[name]=fn;} setAttribute(){} removeAttribute(){}
  replaceChildren(){this.innerHTML='';} insertAdjacentHTML(_,html){this.innerHTML+=html;}
  closest(selector){return selector.split(',').some(s=>s==='#'+this.id ||
    (s==='[data-order]' && this.dataset.order) || (s==='[data-expense]' && this.dataset.expense))?this:null;}
}
const elements=new Map(),get=id=>{if(!elements.has(id))elements.set(id,new Element(id));return elements.get(id);};
const tabs=['summary','orders','operations','inventory','refund-problems'].map(tab=>new Element('',{tab}));
let offline=false,expired=false,empty=false,release=null;
const requests=[],problem={id:8,order_id:9,kind:'late_payment',state:'unknown',label:'Исход возврата неизвестен',
  message:'Ошибка <script> провайдера',attempts:2,next_attempt_at:'2026-10-28T16:02:00Z',sale_state:'payment_conflict'};
const response=(value,status=200)=>({ok:status<400,status,json:async()=>value});
const context=vm.createContext({document:{getElementById:get,querySelectorAll:()=>tabs},Intl,Date,URLSearchParams,
  AbortController,setTimeout,clearTimeout,window:{Telegram:{WebApp:{initData:'signed',ready(){},expand(){}}},scrollTo(){}},
  fetch:async(path,options)=>{
    requests.push({path,options});
    if(release)await release;
    if(offline)throw new TypeError('offline');
    if(expired)return response({error:'expired'},401);
    if(path.startsWith('/api/refund-problems'))return response({items:empty?[]:[problem],next_cursor:null});
    if(path==='/api/orders/9')return response({id:9,recipient_name:'Учебный',created_at:'2026-10-28T16:00:00Z',
      total_kopecks:120000,payment_status:'refund_pending',status:'Отменён',sale_state:'payment_conflict',
      accepted_sale:0,items:[],payment:{state:'succeeded'},refund:problem});
    return response({items:[],receipts:0,refunds:0,expenses:0,cost_of_sales:0,restored_cost:0,cash_flow:0,result:0});
  }});
vm.runInContext(fs.readFileSync(require.resolve('../scentory/static/app.js'),'utf8'),context);
(async()=>{
  await settle();let unblock;release=new Promise(r=>{unblock=r;});tabs[4].events.click();await settle();
  assert.match(get('status').innerHTML,/Загружаем/);assert.equal(get('period').hidden,true);
  unblock();release=null;await settle();
  let text=get('content').innerHTML;
  for(const pattern of [/Заказ №9/,/Поздняя оплата/,/неизвестен/,/Попыток сверки: 2/,/Следующая попытка/,/Конфликт оплаты/])assert.match(text,pattern);
  assert(!text.includes('<script>'));
  get('content').events.click({target:new Element('',{order:'9'})});await settle();
  assert.equal(requests.at(-1).path,'/api/orders/9');assert.equal(requests.at(-1).options.method,undefined);
  assert.match(get('content').innerHTML,/Попыток сверки: 2/);
  assert(!get('content').innerHTML.includes('id="request-refund"'));
  tabs[4].events.click();await settle();offline=true;get('refresh').events.click();await settle();
  assert.match(get('status').innerHTML,/Проверьте соединение/);
  offline=false;expired=true;get('refresh').events.click();await settle();
  assert.match(get('status').innerHTML,/Срок авторизации истёк/);assert.equal(get('content').innerHTML,'');
  expired=false;empty=true;get('refresh').events.click();await settle();
  assert.match(get('content').innerHTML,/Проблемных платежей и незавершённых возвратов нет/);
  assert(!requests.some(r=>r.options.method==='POST'));
  console.log('Mini App recovery: protected data states, safe GET, no new intent, loading/empty/network/auth: OK');
})().catch(error=>{console.error(error);process.exitCode=1;});
