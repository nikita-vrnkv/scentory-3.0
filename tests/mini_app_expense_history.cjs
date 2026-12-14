"use strict";
// Execute the production client against isolated DOM and HTTP boundaries.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const source = fs.readFileSync(require.resolve("../scentory/static/app.js"),"utf8");
const settle = () => new Promise(resolve => setImmediate(resolve));
function harness({storage = new Map(), changes = new Map(), history = null} = {}) {
  class Element {
    constructor(dataset = {}) { this.dataset=dataset;this.value="";this.innerHTML="";this.events={}; }
    addEventListener(name,fn) { this.events[name]=fn; }
    setAttribute() {} removeAttribute() {}
    replaceChildren() { this.innerHTML=""; }
    insertAdjacentHTML(position,html) { this.innerHTML+=html; }
  }
  const elements=new Map(),requests=[];
  const get=id => { if(!elements.has(id)) elements.set(id,new Element());return elements.get(id); };
  const tabs=["summary","orders","operations"].map(tab => new Element({tab}));
  history ||= [{id:1,revision:1,category:"packaging",amount_kopecks:10000,accounting_date:"2026-10-16",
    description:"<script>bad()</script>",author_id:202,recorded_at:"2026-10-16T12:00:00Z",state:"active"}];
  let key=1,offline=false,loseResponse=false,block=null,auth=200;
  const reply=(data,status=200) => ({ok:status<400,status,json:async()=>data});
  const context=vm.createContext({
    window:{Telegram:{WebApp:{initData:"synthetic",ready(){},expand(){}}},scrollTo(){},
      crypto:{randomUUID:()=>`expense-edit-key-${key++}`},
      sessionStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)}},
    document:{getElementById:get,querySelectorAll:()=>tabs},
    Intl,Date,URLSearchParams,AbortController,setTimeout,clearTimeout,
    fetch:async(path,options) => {
      requests.push({path,options});
      if(auth!==200) return reply({error:"expired"},auth);
      if(options.method === "PUT" || path.endsWith("/cancel")) {
        if(block) await block;
        const draft=JSON.parse(options.body),old=history.at(-1);
        if(changes.has(draft.idempotency_key)) return reply(changes.get(draft.idempotency_key));
        if(draft.expected_revision!==old.revision || old.state==="cancelled") return reply({error:"expense_conflict"},409);
        const cancel=path.endsWith("/cancel");
        const parts=cancel?null:draft.amount.replace(",",".").split(".");
        const value={...old,revision:old.revision+1,request_key:draft.idempotency_key,
          state:cancel?"cancelled":"active",category:cancel?old.category:draft.category,
          amount_kopecks:cancel?old.amount_kopecks:Number(parts[0])*100+Number((parts[1]||"").padEnd(2,"0")),
          accounting_date:cancel?old.accounting_date:draft.date,description:cancel?old.description:draft.description.trim()};
        history.push(value);changes.set(draft.idempotency_key,value);
        if(loseResponse) throw new TypeError("response lost after commit");
        return reply(value);
      }
      if(path.includes("/changes/")) {
        if(offline) throw new TypeError("offline reconciliation");
        const value=changes.get(path.split("/").at(-1));
        return value?reply(value):reply({error:"not_found"},404);
      }
      if(path.startsWith("/api/expenses/id/")) return reply({...history.at(-1),history:history.map((r,i)=>({
        ...r,status:i===history.length-1?r.state:"replaced"}))});
      const url=new URL(path,"http://isolated.invalid");
      return reply({start:url.searchParams.get("start"),end:url.searchParams.get("end"),
        receipts:0,refunds:0,expenses:0,cost_of_sales:0,restored_cost:0,cash_flow:0,result:0,
        items:path.startsWith("/api/operations")?[{...history.at(-1),type:"expense",expense_id:1}]:[],next_cursor:null});
    }
  });
  vm.runInContext(source,context);
  return {get,requests,tabs,history,changes,storage,
    open:async()=>{get("expense-number").value="1";get("expense-lookup").events.submit({preventDefault(){}});await settle();},
    fill:()=>{get("edit-amount").value="150,01";get("edit-date").value="2026-09-30";get("edit-description").value="Перенос";},
    submit:()=>get("expense-edit-form").events.submit({preventDefault(){}}),
    click:id=>get(id).events.click(),
    offline:v=>{offline=v;},lose:v=>{loseResponse=v;},block:p=>{block=p;},auth:v=>{auth=v;}};
}
(async()=>{
  const h=harness();await settle();await h.open();h.fill();
  assert.ok(h.get("content").innerHTML.includes("&lt;script&gt;"));
  assert.ok(h.get("content").innerHTML.includes("Действующая"));
  let release;h.block(new Promise(resolve=>{release=resolve;}));h.lose(true);h.offline(true);
  const first=h.submit();await settle();await h.submit();
  assert.equal(h.requests.filter(r=>r.options.method==="PUT").length,1);
  assert.equal(h.get("edit-amount").disabled,true);
  release();await first;
  assert.equal(h.history.length,2);assert.equal(h.storage.size,1);
  assert.ok(h.get("edit-status").innerHTML.includes("не подтверждён"));
  const pending=[...h.storage.values()][0];
  // Reload must restore the original intent and reconcile before another mutation.
  const reload=harness({storage:h.storage,changes:h.changes,history:h.history});await settle();
  assert.equal(reload.get("edit-amount").value,"150,01");
  assert.equal(reload.get("edit-amount").disabled,true);
  await reload.click("edit-reconcile");await settle();
  assert.equal(reload.requests.filter(r=>r.options.method==="PUT").length,0);
  assert.equal(reload.storage.size,0);assert.equal(reload.get("edit-amount").disabled,false);
  assert.ok(reload.get("content").innerHTML.includes("Заменённая"));
  assert.ok(reload.get("edit-status").innerHTML.includes("подтверждено"));
  reload.get("start").value="2020-01-01";
  reload.tabs[0].events.click();await settle();
  assert.ok(!reload.requests.at(-1).path.includes("2020-01-01"));
  await reload.open();
  // A concurrent server revision cannot be overwritten by this older form.
  reload.history.push({...reload.history.at(-1),revision:3,description:"Другая форма"});
  reload.fill();await reload.submit();
  assert.equal(reload.history.length,3);assert.equal(reload.get("edit-save").disabled,true);
  assert.ok(reload.get("edit-status").innerHTML.includes("Конфликт"));
  await reload.click("edit-reload");await settle();
  assert.equal(reload.get("edit-description").value,"Другая форма");
  assert.equal(reload.get("edit-save").disabled,false);
  reload.click("edit-cancel");assert.equal(reload.get("edit-cancel-confirm").hidden,false);
  reload.lose(true);reload.offline(true);
  await reload.click("edit-cancel-confirm");
  assert.equal(reload.history.at(-1).state,"cancelled");
  assert.ok(reload.get("edit-status").innerHTML.includes("не подтверждён"));
  reload.lose(false);reload.offline(false);await reload.click("edit-reconcile");await settle();
  assert.equal(reload.history.length,4);assert.equal(reload.get("edit-save").disabled,true);
  assert.ok(reload.get("content").innerHTML.includes("Отменённая"));
  // Absent mutation is retried only after GET, with the exact stored body/key/version.
  const missing=harness({storage:new Map([["scentory-pending-change",pending]])});await settle();
  await missing.click("edit-reconcile");await settle();
  const flow=missing.requests.filter(r=>r.path.includes("/changes/") || r.options.method==="PUT");
  assert.ok(flow[0].path.includes("/changes/"));
  assert.deepEqual(JSON.parse(flow[1].options.body),JSON.parse(pending).data);
  assert.equal(missing.history.length,2);
  const expired=harness();await settle();await expired.open();expired.fill();expired.auth(401);
  await expired.submit();
  assert.ok(expired.get("edit-status").innerHTML.includes("авторизации истёк"));
  assert.equal(expired.history.length,1);assert.equal(expired.get("edit-amount").disabled,true);
  console.log("Mini App expense history, edit/cancel uncertainty, reload, concurrency, auth and safe retry: OK");
})().catch(error=>{console.error(error);process.exitCode=1;});
