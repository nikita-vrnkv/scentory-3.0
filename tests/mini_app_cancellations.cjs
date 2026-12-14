"use strict";
// Actual app.js, delayed HTTP responses and DOM nodes that really disappear on refresh.
const assert=require("node:assert/strict"),fs=require("node:fs"),vm=require("node:vm");
const source=fs.readFileSync(require.resolve("../scentory/static/app.js"),"utf8");
const settle=()=>new Promise(resolve=>setImmediate(resolve));
function harness() {
  const elements=new Map(),dynamic=["cancel-status","confirm-cancel","cancel-confirmation","cancel-order"];
  let html="",state="active",holdGet=false,releaseGet,resolvePost,rejectPost;
  class Element {
    constructor(id="",dataset={}){Object.assign(this,{id,dataset,value:"",textContent:"",events:{},disabled:false});}
    addEventListener(name,fn){this.events[name]=fn;}setAttribute(){}removeAttribute(){}
    closest(selectors){return selectors.split(",").some(s=>s==="#"+this.id||(s==="[data-order]"&&this.dataset.order))?this:null;}
    replaceChildren(){this.innerHTML="";}insertAdjacentHTML(_,value){this.innerHTML+=value;}
    get innerHTML(){return this.id==="content"?html:this.html||"";}
    set innerHTML(value){
      if(this.id==="content"){html=value;for(const id of dynamic)elements.delete(id);}
      else this.html=value;
    }
  }
  const get=id=>{
    if(dynamic.includes(id)&&!html.includes('id="'+id+'"'))return null;
    if(!elements.has(id))elements.set(id,new Element(id));return elements.get(id);
  };
  const response=(data,status=200)=>({ok:status<400,status,json:async()=>data});
  const order=()=>({id:1,recipient_name:"Покупатель",created_at:"2026-10-28T00:00:00Z",
    status:state==="cancelled"?"Отменён":"Новый",payment_status:state==="paid"?"paid":"pending",
    sale_state:{active:"awaiting_payment",cancelled:"cancelled",paid:"accepted"}[state],
    accepted_sale:state==="paid"?1:0,total_kopecks:120000,items:[],payment:null,refund:null});
  const context=vm.createContext({window:{Telegram:{WebApp:{initData:"synthetic",ready(){},expand(){}}},scrollTo(){}},
    document:{getElementById:get,querySelectorAll:()=>[]},Intl,Date,URLSearchParams,AbortController,setTimeout,clearTimeout,
    fetch:path=>{
      if(path.endsWith("/cancel"))return new Promise((resolve,reject)=>{resolvePost=resolve;rejectPost=reject;});
      if(path==="/api/orders/1") {
        const snapshot=order();
        if(holdGet){holdGet=false;return new Promise(resolve=>{releaseGet=()=>resolve(response(snapshot));});}
        return Promise.resolve(response(snapshot));
      }
      return Promise.resolve(response({items:[],start:"2026-10-01",end:"2026-10-28"}));
    }});
  vm.runInContext(source,context);
  const click=(id,dataset={})=>{const button=get(id);button.dataset=dataset;return get("content").events.click({target:button});};
  return {get,click,state:value=>{state=value;},holdNextGet:()=>{holdGet=true;},releaseGet:()=>releaseGet(),
    postSuccess:()=>resolvePost(response({sale_state:"cancelled"})),
    postLost:()=>rejectPost(new TypeError("lost response")),
    postError:status=>resolvePost(response({message:"Заказ уже изменён",error:"expired"},status)),
    open:async()=>{const button=new Element("open",{order:"1"});get("content").events.click({target:button});await settle();}};
}
(async()=>{
  for(const outcome of ["lost-committed","conflict","lost-active","success","expired-auth"]) {
    const h=harness();await settle();await h.open();h.click("cancel-order",{id:"1"});
    const cancellation=h.click("confirm-cancel",{id:"1"});
    h.holdNextGet();const refresh=h.get("refresh").events.click();
    assert.equal(h.get("cancel-status"),null,"Refreshing removes the old result node");
    h.state(outcome==="conflict"?"paid":outcome==="lost-active"?"active":"cancelled");
    if(outcome==="success")h.postSuccess();
    else if(outcome==="conflict"||outcome==="expired-auth")h.postError(outcome==="conflict"?409:401);
    else h.postLost();
    await assert.doesNotReject(cancellation);
    const current=h.get("content").innerHTML;
    if(outcome==="lost-active") {
      assert.match(h.get("status").innerHTML,/Ответ не подтверждён/);
      assert.equal(h.get("confirm-cancel").disabled,false);
    } else if(outcome==="expired-auth") {
      assert.equal(current,"");assert.match(h.get("status").innerHTML,/Срок авторизации истёк/);
    } else {
      assert.match(current,outcome==="conflict"?/Продажа подтверждена/:/Заказ отменён. Резерв освобождён/);
      assert.equal(h.get("cancel-order"),null);
    }
    // The earlier GET captured active. It must not overwrite the post-action reconciliation.
    h.releaseGet();await refresh;await settle();
    assert.equal(h.get("content").innerHTML,current);
    if(outcome==="lost-active")assert.match(h.get("status").innerHTML,/Ответ не подтверждён/);
  }
  console.log("Mini App cancellation refresh race: lost/committed, conflict, retry, success and auth: OK");
})().catch(error=>{console.error(error);process.exitCode=1;});
