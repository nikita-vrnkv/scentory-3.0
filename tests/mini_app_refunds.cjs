"use strict";
// Runs the actual browser script with an isolated DOM and provider-free HTTP boundary.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../scentory/static/app.js"),"utf8");
const settle = () => new Promise(resolve => setImmediate(resolve));
function harness(late = false, historical = false) {
  class Element {
    constructor(id="",dataset={}) { this.id=id;this.dataset=dataset;this.value="";this.innerHTML="";this.textContent="";this.events={}; }
    addEventListener(name,fn) { this.events[name]=fn; }
    setAttribute() {} removeAttribute() {}
    replaceChildren() { this.innerHTML=""; }
    insertAdjacentHTML(position,html) { this.innerHTML+=html; }
    closest(selector) {
      return selector.split(",").some(s => s === "#"+this.id ||
        (s === "[data-order]" && this.dataset.order) ||
        (s === "[data-expense]" && this.dataset.expense)) ? this : null;
    }
  }
  const elements=new Map(), requests=[];
  const get=id=>{if(!elements.has(id))elements.set(id,new Element(id));return elements.get(id);};
  const tabs=["summary","orders","operations","inventory"].map(tab=>new Element("",{tab}));
  let state=null, lose=false, block=null, auth=false;
  const refund=()=>state ? {id:7,state,label:{pending:"Возврат обрабатывается ЮKassa",succeeded:"Возврат подтверждён",canceled:"Возврат отменён ЮKassa",unknown:"Исход возврата неизвестен"}[state],
    message:state==="unknown"?"Требуется ручная проверка":"",kind:late?"late_payment":"sale",provider_refund_id:"provider-refund",
    stock_restored:state==="succeeded"&&!late&&!historical,
    succeeded_at:state==="succeeded"?"2026-10-16T12:00:00Z":null} : null;
  const order=()=>({id:1,recipient_name:"Покупатель",created_at:"2026-10-01T12:00:00Z",status:"Новый",
    total_kopecks:1550000,payment_status:state==="succeeded"?"refunded":state?"refund_pending":"paid",
    payment:{state:"succeeded",provider_charge_id:"provider-payment",telegram_charge_id:"telegram-payment"},
    sale_state:late?"payment_conflict":"accepted",accepted_sale:late?0:1,sale_reason:late?"reservation_expired":null,
    refund:refund(),items:[{product_name:"Dior",volume_ml:100,quantity:1,price_kopecks:1550000,unit_cost_kopecks:1030000}]});
  const response=(data,status=200)=>({ok:status<400,status,json:async()=>data});
  const context=vm.createContext({window:{Telegram:{WebApp:{initData:"synthetic",ready(){},expand(){}}},scrollTo(){}},
    document:{getElementById:get,querySelectorAll:()=>tabs},Intl,Date,URLSearchParams,AbortController,setTimeout,clearTimeout,
    fetch:async(path,options)=>{
      requests.push({path,options});
      if(auth)return response({error:"expired"},401);
      if(path==="/api/orders/1/refund") {
        state="pending";
        if(block)await block;
        if(lose)throw new TypeError("lost POST response");
        return response(refund());
      }
      if(path==="/api/orders/1")return response(order());
      if(path==="/api/inventory")return response({items:[{product_id:1,name:"Dior",seed_key:"TEST",volume_ml:100,
        on_hand:state==="succeeded"&&!late?10:9,reserved:0,available:state==="succeeded"&&!late?10:9}],
        reservations:[],movements:state==="succeeded"&&!late?[{id:9,type:"refund",product_name:"Dior",
          delta_on_hand:1,delta_reserved:0,occurred_at:"2026-10-16T12:00:00Z",author_id:202,
          operation_key:"sale-refund:order:1:product:1",order_id:1,reservation_id:null,payment_id:"p1",refund_request_id:7}]:[]});
      const url=new URL(path,"http://isolated.invalid");
      if(url.pathname==="/api/orders") {
        const {refund,payment,items,...listOrder}=order();
        return response({items:[listOrder],next_cursor:null});
      }
      return response({start:url.searchParams.get("start"),end:url.searchParams.get("end"),
        receipts:0,refunds:0,expenses:0,cost_of_sales:0,restored_cost:0,cash_flow:0,result:0,
        items:[],next_cursor:null});
    }});
  vm.runInContext(source,context);
  const click=(id,dataset={})=>{const element=get(id);element.dataset=dataset;return get("content").events.click({target:element});};
  return {get,tabs,requests,click,state:v=>{state=v;},lose:v=>{lose=v;},block:v=>{block=v;},auth:v=>{auth=v;},
    open:async()=>{click("open-order",{order:"1"});await settle();},
    request:()=>click("request-refund",{id:"1",kind:late?"late_payment":"sale",retry:state==="canceled"?"7":"",amount:"1550000"})};
}
(async()=>{
  const h=harness();await settle();await h.open();
  assert.match(h.get("content").innerHTML,/Полный тестовый возврат/);
  h.request();assert.equal(h.requests.filter(r=>r.path.endsWith("/refund")).length,0);
  assert.match(h.get("refund-confirmation").innerHTML,/15\s500/);
  assert.match(h.get("refund-confirmation").innerHTML,/пригодными к продаже/);
  h.click("dismiss-refund");assert.equal(h.get("refund-confirmation").hidden,true);
  h.request();let release;h.block(new Promise(r=>{release=r;}));
  const first=h.click("confirm-refund");await settle();await h.click("confirm-refund");
  assert.equal(h.requests.filter(r=>r.path.endsWith("/refund")).length,1);
  assert.equal(h.get("confirm-refund").disabled,true);
  assert.deepEqual(JSON.parse(h.requests.find(r=>r.path.endsWith("/refund")).options.body),{confirmed:true});
  release();await first;
  assert.match(h.get("content").innerHTML,/Возврат обрабатывается/);
  assert.match(h.get("content").innerHTML,/До подтверждения деньги, товар и себестоимость не меняются/);
  assert.ok(!h.get("content").innerHTML.includes("id=\"request-refund\""));

  const lost=harness();await settle();await lost.open();lost.request();lost.lose(true);
  await lost.click("confirm-refund");
  assert.match(lost.get("refund-status").textContent,/исход возврата неизвестен/);
  assert.equal(lost.get("request-refund").disabled,true);
  lost.state("succeeded");lost.get("refresh").events.click();await settle();
  assert.match(lost.get("content").innerHTML,/Возврат подтверждён/);
  assert.match(lost.get("content").innerHTML,/Товар и сохранённая себестоимость восстановлены/);
  assert.equal(lost.requests.filter(r=>r.path.endsWith("/refund")).length,1);
  lost.click("back");await settle();lost.tabs[3].events.click();await settle();
  assert.equal(lost.requests.at(-1).path,"/api/inventory");
  assert.match(lost.get("content").innerHTML,/На складе<strong>10/);
  assert.match(lost.get("content").innerHTML,/Возврат продажи №9/);
  assert.match(lost.get("content").innerHTML,/Возврат №7/);
  assert.ok(!lost.get("content").innerHTML.includes("Резерв №null"));

  const canceled=harness();await settle();canceled.state("canceled");await canceled.open();
  assert.match(canceled.get("content").innerHTML,/Новая попытка полного возврата/);
  canceled.request();await canceled.click("confirm-refund");
  assert.deepEqual(JSON.parse(canceled.requests.find(r=>r.path.endsWith("/refund")).options.body),{confirmed:true,retry_of:7});
  const current=canceled.requests.find(r=>r.path.startsWith("/api/summary"));
  canceled.get("start").value="2020-01-01";
  canceled.tabs[0].events.click();await settle();
  assert.equal(new URL(canceled.requests.at(-1).path,"http://isolated.invalid").searchParams.get("start"),
    new URL(current.path,"http://isolated.invalid").searchParams.get("start"));
  await canceled.open();canceled.state("unknown");canceled.get("refresh").events.click();await settle();
  assert.match(canceled.get("content").innerHTML,/Требуется ручная проверка/);
  assert.ok(!canceled.get("content").innerHTML.includes("id=\"request-refund\""));
  canceled.state(null);canceled.get("refresh").events.click();await settle();canceled.request();canceled.auth(true);
  await canceled.click("confirm-refund");assert.equal(canceled.get("content").innerHTML,"");
  assert.match(canceled.get("status").innerHTML,/Срок авторизации истёк/);
  const late=harness(true);await settle();late.state("pending");await late.open();
  assert.match(late.get("content").innerHTML,/Конфликт оплаты/);
  assert.match(late.get("content").innerHTML,/Резерв закончился, оформляется возврат/);
  assert.match(late.get("content").innerHTML,/Себестоимость не признана/);
  assert.ok(!late.get("content").innerHTML.includes('id="request-refund"'));
  late.state("succeeded");late.get("refresh").events.click();await settle();
  assert.match(late.get("content").innerHTML,/Полный возврат подтверждён/);
  assert.match(late.get("content").innerHTML,/Продажа не принята/);
  assert.match(late.get("content").innerHTML,/Возврат поздней оплаты. Товар и себестоимость не меняются/);
  late.state("canceled");late.get("refresh").events.click();await settle();late.request();
  assert.match(late.get("refund-confirmation").innerHTML,/Вернуть позднюю оплату/);
  assert.match(late.get("refund-confirmation").innerHTML,/склад и себестоимость не меняются/);
  const lateList=harness(true);await settle();lateList.state("succeeded");
  lateList.tabs[1].events.click();await settle();
  assert.match(lateList.get("content").innerHTML,/Полный возврат подтверждён/);
  assert.ok(!lateList.get("content").innerHTML.includes("оформляется возврат"));
  const historical=harness(false,true);await settle();historical.state("succeeded");await historical.open();
  assert.match(historical.get("content").innerHTML,/без нового складского движения/);
  assert.ok(!historical.get("content").innerHTML.includes("Товар и сохранённая себестоимость восстановлены"));
  console.log("Mini App refund confirmation, concurrency, lost response, refresh, retry, period and auth: OK");
})().catch(error=>{console.error(error);process.exitCode=1;});
