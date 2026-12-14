"use strict";
// Actual client, isolated DOM, durable server result and intentionally lost responses.
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm");
const source=fs.readFileSync(require.resolve("../scentory/static/app.js"),"utf8");
const settle=()=>new Promise(resolve=>setImmediate(resolve));
function harness(storage=new Map(),server={stock:0,receipts:new Map()}) {
  class Element {
    constructor(id="",dataset={}) {Object.assign(this,{id,dataset,value:"",innerHTML:"",textContent:"",events:{}});}
    addEventListener(name,fn){this.events[name]=fn;} setAttribute(){} removeAttribute(){}
    replaceChildren(){this.innerHTML="";} insertAdjacentHTML(_,html){this.innerHTML+=html;}
    closest(){return null;}
  }
  const elements=new Map(),get=id=>{if(!elements.has(id))elements.set(id,new Element(id));return elements.get(id);};
  const tabs=["summary","orders","operations","inventory"].map(tab=>new Element("",{tab}));
  const requests=[];let lost=false,offline=false,expired=false,release=null;
  const response=(data,status=200)=>({ok:status<400,status,json:async()=>data});
  const context=vm.createContext({document:{getElementById:get,querySelectorAll:()=>tabs},
    window:{Telegram:{WebApp:{initData:"synthetic",ready(){},expand(){}}},scrollTo(){},
      sessionStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)}},
    Intl,Date,URLSearchParams,AbortController,setTimeout,clearTimeout,crypto:require("node:crypto").webcrypto,
    fetch:async(path,options)=>{
      requests.push({path,options});
      if(expired)return response({error:"expired"},401);
      if(offline)throw new TypeError("network down");
      if(path==="/api/inventory")return response({items:[{product_id:1,name:"Длинный аромат <script>",volume_ml:70,on_hand:server.stock,reserved:0,available:server.stock}],movements:[...server.receipts.values()],reservations:server.reservations||[]});
      if(path==="/api/inventory/receipts") {
        const data=JSON.parse(options.body);
        if(!server.receipts.has(data.idempotency_key)) {
          server.stock+=data.quantity;
          server.receipts.set(data.idempotency_key,{product_id:data.product_id,delta_on_hand:data.quantity,delta_reserved:0,
            id:server.receipts.size+1,type:"receipt",product_name:"Аромат",occurred_at:"2026-10-27T10:00:00Z",author_id:202,operation_key:data.idempotency_key});
        }
        if(release)await release;
        if(lost)throw new TypeError("POST response lost");
        return response(server.receipts.get(data.idempotency_key));
      }
      if(path.startsWith("/api/inventory/receipts/")) {
        const data=server.receipts.get(path.split("/").at(-1));
        if(lost && data)throw new TypeError("GET response lost");
        return response(data||{},data?200:404);
      }
      return response({items:[],start:"2026-10-01",end:"2026-10-27",receipts:0,refunds:0,expenses:0,cost_of_sales:0,restored_cost:0,cash_flow:0,result:0});
    }});
  vm.runInContext(source,context);
  const submit=()=>get("inventory-form").events.submit({preventDefault(){}});
  return {get,tabs,requests,storage,server,submit,open:async()=>{tabs[3].events.click();await settle();},
    lost:v=>{lost=v;},offline:v=>{offline=v;},expired:v=>{expired=v;},block:v=>{release=v;}};
}
(async()=>{
  const h=harness();await settle();await h.open();
  assert.match(h.get("content").innerHTML,/Доступно/);assert.match(h.get("content").innerHTML,/Журнал.*пуст/);
  assert.ok(!h.get("content").innerHTML.includes("<script>"));
  assert.match(h.get("content").innerHTML,/Активных резервов нет/);
  h.server.reservations=[{id:3,order_id:4,recipient_name:"<script>покупатель",expires_at:"2026-10-27T10:02:00Z",items:[{name:"Длинный аромат <script>",quantity:2}]}];
  await h.open();
  assert.match(h.get("content").innerHTML,/Резерв №3 · Заказ №4/);
  assert.match(h.get("content").innerHTML,/Срок:/);
  assert.match(h.get("content").innerHTML,/2 шт/);
  assert.match(h.get("content").innerHTML,/data-order="4"/);
  assert.ok(!h.get("content").innerHTML.includes("<script>"));
  h.get("inventory-product").value="1";
  for(const value of ["0","-1","1.5","2,5","abc"]) {
    h.get("inventory-quantity").value=value;await h.submit();
    assert.equal(h.requests.filter(r=>r.options.method==="POST").length,0);
  }
  h.get("inventory-quantity").value="10";let release;h.block(new Promise(r=>{release=r;}));
  const first=h.submit();await settle();await h.submit();
  assert.equal(h.requests.filter(r=>r.options.method==="POST").length,1);
  assert.equal(h.get("inventory-save").disabled,true);release();await first;await settle();
  assert.equal(h.server.stock,10);assert.match(h.get("inventory-status").innerHTML,/записано/);
  assert.match(h.get("content").innerHTML,/receipt|Поступление/);
  assert.equal(h.storage.size,0);
  h.block(null);h.lost(true);h.get("inventory-quantity").value="2";await h.submit();
  const posts=h.requests.filter(r=>r.options.method==="POST");
  assert.notEqual(JSON.parse(posts[0].options.body).idempotency_key,JSON.parse(posts[1].options.body).idempotency_key);
  assert.equal(h.server.stock,12);assert.match(h.get("inventory-status").innerHTML,/не подтверждён/);
  assert.equal(h.get("inventory-product").disabled,true);assert.equal(h.storage.size,1);
  const recovered=harness(h.storage,h.server);await settle();await recovered.open();await recovered.submit();await settle();
  assert.equal(recovered.server.stock,12);assert.equal(recovered.requests.filter(r=>r.options.method==="POST").length,0);
  assert.match(recovered.get("inventory-status").innerHTML,/записано/);assert.equal(h.storage.size,0);
  recovered.offline(true);recovered.get("refresh").events.click();await settle();
  assert.match(recovered.get("status").innerHTML,/Проверьте соединение/);
  recovered.offline(false);recovered.expired(true);recovered.get("refresh").events.click();await settle();
  assert.equal(recovered.get("content").innerHTML,"");assert.equal(recovered.get("inventory-product").innerHTML,"");
  assert.match(recovered.get("status").innerHTML,/Срок авторизации истёк/);
  console.log("Mini App inventory validation, duplicate click, lost reply, reload reconciliation, new key, network and auth: OK");
})().catch(error=>{console.error(error);process.exitCode=1;});
