import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";

const script=readFileSync(new URL("../src/agentlink/host/panel/panel.js", import.meta.url),"utf8");
function setup(){
  const elements=new Map();
  function element(tag,textContent){
    return {tag,textContent,children:[],setAttribute(){},append(...n){this.children.push(...n)},
      replaceChildren(...n){this.children=n},addEventListener(k,f){this[k]=f}};
  }
  const get=id=>{
    if(!elements.has(id))elements.set(id,element("div"));
    return elements.get(id);
  };
  const state={selected:[],external:new Map(),favorites:new Map(),dshToStart:new Set()};
  const calls=[];
  const session={native_session_id:"n",title:"Demo",available:true};
  const ctx={state,get,element,externalPrefix:"external:",nodeNames:new Map(),nativeTitles:new Map(),presenceLabels:{},
    api:async(path,body)=>{calls.push([path,body]);return {session_id:"dsh",desktop_native:true}},
    action:work=>work(),loadExternal:async()=>{},note(){},loadDshDesktop:async()=>{session.session_id="dsh"},
    currentGroup:()=>null,sidebarMembers:()=>new Set(state.selected),favorites:()=>[],
    dshSidebarCards:()=>new Map([["n",session]]),placeholder:()=>element("p"),externalTitle:n=>n.native_title,
    fixedRoot:()=>false,favoriteKey:()=>"",chooseMember:(key,on)=>{state.selected=on?[key]:[]}};
  for (const name of ["favoriteKey","displayName","renameButton","renderExternal","renderDshDesktop"]) {
    const start=script.indexOf("function "+name+"(");
    vm.runInNewContext(script.slice(start,script.indexOf("\n}",start)+2),ctx);
  }
  return {...ctx,calls};
}

test("DeepSeek checks prepare once and unchecks without a second prepare",async()=>{
  const ui=setup();
  const check=()=>ui.get("dsh-desktop-sessions").children[0].children[0].children[0];
  ui.renderDshDesktop();
  assert.equal(check().type,"checkbox");
  assert.equal(ui.get("dsh-desktop-sessions").children[0].children[1].children[0].textContent,"改名");
  await check().change();
  ui.renderDshDesktop();
  assert.equal(check().checked,true);
  await check().change();
  assert.deepEqual(ui.state.selected,[]);
  assert.deepEqual(ui.calls.map(c=>c[0]),["dsh-desktop-sessions/prepare"]);
});

test("external headings use manifest names; remove targets only the selected instance",async()=>{
  const ui=setup();
  for (const [id,name] of [["a","Example Client"],["b","Other"],["a","Example Client"]]) {
    const idx=String(ui.state.external.size);
    ui.state.external.set("external:"+idx,{backend:"alap:"+id,adapter_name:name,session_id:idx,
      label:"Demo",instance_id:"inst"+idx,native_session_id:"n",catalog_selected:1});
  }
  ui.renderExternal();
  const groups=ui.get("external-sessions").children;
  assert.deepEqual(groups.filter(e=>e.tag==="h3").map(e=>e.textContent),["Example Client","Other"]);
  assert.equal(groups[1].children.length,2);
  assert.equal(ui.get("opencode-sessions").children[0].tag,"p");
  const remove=groups[1].children[1].children[1].children[0];
  assert.equal(remove.textContent,"取消常用");
  await remove.click();
  assert.deepEqual(JSON.parse(JSON.stringify(ui.calls)),[["adapters",
    {action:"select",id:"a",instance_id:"inst2",native_session_id:"n",selected:false}]]);
});

test("custom names take precedence over refreshed titles and stay scoped to the harness", () => {
  const ui=setup();
  for (const h of ["codex","dsh","opencode"]) {
    ui.nodeNames.set(h+":n",h+" custom");
    ui.nativeTitles.set(h+":n","original");
    assert.equal(ui.displayName(h,"n"),h+" custom");
    assert.equal(ui.renameButton(h,"n","original").textContent,"改名");
  }
});
