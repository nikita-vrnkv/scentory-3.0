"use strict";
// Real client script with isolated DOM/HTTP and draft storage; never live services.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../scentory/static/app.js"),"utf8");
const settle = () => new Promise(resolve => setImmediate(resolve));
function harness(storage = new Map()) {
  class Element {
    constructor(dataset = {}) { this.dataset=dataset;this.value="";this.innerHTML="";this.events={}; }
    addEventListener(name,fn) { this.events[name]=fn; }
    setAttribute() {} removeAttribute() {}
    replaceChildren() { this.innerHTML=""; }
    insertAdjacentHTML(position,html) { this.innerHTML+=html; }
  }
  const elements=new Map(), requests=[], ledger=new Map();
  const get=id => { if(!elements.has(id)) elements.set(id,new Element());return elements.get(id); };
  const tabs=["summary","orders","operations"].map(tab => new Element({tab}));
  let nextKey=1, losePost=false, loseGet=false, blockPost=null, invalidPost=false;
  const response=(data,status=200) => ({ok:status<400,status,json:async()=>data});
  const context=vm.createContext({
    window:{Telegram:{WebApp:{initData:"synthetic",ready(){},expand(){}}},
      crypto:{randomUUID:()=>`expense-client-000${nextKey++}`},
      sessionStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)}},
    document:{getElementById:get,querySelectorAll:()=>tabs},
    Intl,Date,URLSearchParams,AbortController,setTimeout,clearTimeout,
    fetch:async(path,options) => {
      requests.push({path,options});
      if(path==="/api/expenses") {
        const data=JSON.parse(options.body);
        if(blockPost) await blockPost;
        if(invalidPost) return response({error:"invalid_expense",message:"Неверная сумма"},400);
        const parts=data.amount.replace(",",".").split(".");
        const value={id:ledger.size+1,amount_kopecks:Number(parts[0])*100+Number((parts[1]||"").padEnd(2,"0")),
          category:data.category,description:data.description.trim(),accounting_date:data.date};
        ledger.set(data.idempotency_key,value);
        if(losePost) throw new TypeError("simulated lost response after commit");
        return response(value,201);
      }
      if(path.startsWith("/api/expenses/")) {
        if(loseGet) throw new TypeError("simulated offline reconciliation");
        const value=ledger.get(path.split("/").at(-1));
        return value?response(value):response({error:"not_found"},404);
      }
      const url=new URL(path,"http://isolated.invalid");
      return response({start:url.searchParams.get("start"),end:url.searchParams.get("end"),
        receipts:0,refunds:0,expenses:0,cost_of_sales:0,restored_cost:0,cash_flow:0,result:0,items:[],next_cursor:null});
    }
  });
  vm.runInContext(source,context);
  return {get,requests,ledger,tabs,storage,
    offline:(post,get)=>{losePost=post;loseGet=get;},block:p=>{blockPost=p;},invalid:v=>{invalidPost=v;},
    submit:()=>get("expense-form").events.submit({preventDefault(){}}),
    fill:()=>{get("expense-category").value="packaging";get("expense-amount").value="100,01";
      get("expense-date").value="2026-10-16";get("expense-description").value="Упаковка";}};
}
(async()=>{
  const h=harness();await settle();h.fill();
  let release;h.block(new Promise(resolve=>{release=resolve;}));h.offline(true,true);
  const first=h.submit();await settle();await h.submit();
  assert.equal(h.requests.filter(r=>r.path==="/api/expenses").length,1);
  assert.equal(h.get("expense-amount").disabled,true);
  assert.ok(!h.get("expense-status").innerHTML.includes("записан:"));
  release();await first;
  assert.ok(h.get("expense-status").innerHTML.includes("не подтверждён"));
  assert.equal(h.ledger.size,1);assert.equal(h.storage.size,1);
  h.get("start").value="2020-01-01"; // Unapplied draft must not change summary refresh.
  h.offline(false,false);await h.submit();await settle();
  assert.equal(h.requests.filter(r=>r.path==="/api/expenses").length,1);
  assert.ok(h.get("expense-status").innerHTML.includes("записан:"));
  assert.ok(!h.requests.at(-1).path.includes("2020-01-01"));
  assert.equal(h.storage.size,0);assert.equal(h.get("expense-amount").disabled,false);
  h.fill();await h.submit();assert.equal(h.ledger.size,2);
  const posts=h.requests.filter(r=>r.path==="/api/expenses");
  assert.notEqual(JSON.parse(posts[0].options.body).idempotency_key,JSON.parse(posts[1].options.body).idempotency_key);
  const restored=new Map([["scentory-pending-expense",posts[0].options.body]]);
  const reload=harness(restored);await settle();reload.ledger.set(...h.ledger.entries().next().value);
  assert.equal(reload.get("expense-amount").disabled,true);
  await reload.submit();assert.equal(reload.requests.filter(r=>r.path==="/api/expenses").length,0);
  // A definitely absent draft is reconciled before a safe retry with its original key.
  const missing=harness(new Map([["scentory-pending-expense",posts[0].options.body]]));await settle();
  await missing.submit();
  const flow=missing.requests.filter(r=>r.path.startsWith("/api/expenses"));
  assert.ok(flow[0].path.startsWith("/api/expenses/"));assert.equal(flow[1].options.body,posts[0].options.body);
  const bad=harness();await settle();bad.fill();bad.invalid(true);await bad.submit();
  assert.equal(bad.storage.size,0);assert.equal(bad.get("expense-amount").disabled,false);
  assert.ok(bad.get("expense-status").innerHTML.includes("Неверная сумма"));
  const conflict=harness(new Map([["scentory-pending-expense",posts[0].options.body]]));await settle();
  conflict.ledger.set(JSON.parse(posts[0].options.body).idempotency_key,{...h.ledger.values().next().value,description:"Другое"});
  await conflict.submit();assert.ok(conflict.get("expense-status").innerHTML.includes("Конфликт"));
  assert.ok(!conflict.get("expense-status").innerHTML.includes("записан:"));
  console.log("Mini App expense uncertainty, reconciliation, double click, reload, conflict and new intent: OK");
})().catch(error=>{console.error(error);process.exitCode=1;});
