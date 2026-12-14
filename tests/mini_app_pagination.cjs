"use strict";
// Run with node tests/mini_app_pagination.cjs. No network or production credentials.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
class Element {
  constructor(dataset = {}) { this.dataset = dataset; this.value = ""; this.innerHTML = ""; this.events = {}; }
  addEventListener(name, callback) { this.events[name] = callback; }
  setAttribute() {}
  removeAttribute() {}
  replaceChildren() { this.innerHTML = ""; }
  insertAdjacentHTML(position, html) { this.innerHTML += html; }
}
const elements = new Map();
const get = (id) => {
  if (!elements.has(id)) elements.set(id, new Element());
  return elements.get(id);
};
const tabs = ["summary", "orders", "operations"].map(tab => new Element({tab}));
const requests = [];
const context = vm.createContext({
  window: {Telegram:{WebApp:{initData:"isolated-synthetic",ready(){},expand(){}}}},
  document: {getElementById:get,querySelectorAll:() => tabs},
  Intl, Date, URLSearchParams, AbortController, setTimeout, clearTimeout,
  fetch: async (path) => {
    const url = new URL(path, "http://isolated.invalid");
    requests.push(url);
    const data = {start:url.searchParams.get("start"),end:url.searchParams.get("end"),
      receipts:0,refunds:0,expenses:0,cost_of_sales:0,restored_cost:0,cash_flow:0,result:0,
      items:[{id:1,type:"receipt",amount_kopecks:100,occurred_at:"2026-10-01T12:00:00Z",
              description:"Isolated receipt",order_id:1}],next_cursor:"test-cursor"};
    return {ok:true,json:async() => data};
  },
});
vm.runInContext(fs.readFileSync(require.resolve("../scentory/static/app.js"), "utf8"), context);
const settle = () => new Promise(resolve => setImmediate(resolve));
(async () => {
  await settle();
  tabs[2].events.click();
  await settle();
  assert.equal(get("filter-title").textContent,"Тип операции");
  const appliedStart = requests.at(-1).searchParams.get("start");
  const appliedEnd = requests.at(-1).searchParams.get("end");
  get("start").value = "2026-09-01";
  get("end").value = "2026-09-30";
  get("more").events.click();
  await settle();
  assert.equal(requests.at(-1).searchParams.get("start"), appliedStart);
  assert.equal(requests.at(-1).searchParams.get("end"), appliedEnd);
  assert.equal(requests.at(-1).searchParams.get("cursor"), "test-cursor");
  assert.ok(get("content").innerHTML.includes(appliedStart));
  get("period").events.submit({preventDefault(){}});
  await settle();
  assert.equal(requests.at(-1).searchParams.get("start"), "2026-09-01");
  assert.equal(requests.at(-1).searchParams.get("end"), "2026-09-30");
  assert.equal(requests.at(-1).searchParams.get("cursor"), null);
  assert.ok(get("content").innerHTML.includes("2026-09-01"));
  console.log("Mini App period pagination regression: OK");
})().catch(error => { console.error(error); process.exitCode = 1; });
