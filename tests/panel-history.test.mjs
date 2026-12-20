import test from "node:test";
import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";

const js = readFileSync(new URL("../src/agentlink/host/panel/panel.js", import.meta.url), "utf8");
const functions = ["renderHistory", "loadHistory", "favoriteKey"].map(name => {
  const start = js.indexOf("function " + name + "(");
  return (name === "loadHistory" ? "async " : "") + js.slice(start, js.indexOf("\n}", start)+2);
}).join("\n");

function panel(harness, card) {
  const controls = {};
  const changes = [];
  const state = {favorites:new Map(), external:new Map()};
  const element = () => ({
    children:[], value:"", setAttribute(){}, replaceChildren(){ this.children=[]; },
    append(...items){this.children.push(...items);},
    addEventListener(type, handler){this["on"+type]=handler;}
  });
  const get = id => controls[id] ??= element();
  get("history-harness").value = harness;
  const load = vm.runInNewContext(functions+"\nloadHistory", {
    state, get, element, URLSearchParams, history:{rows:new Map(),request:0},
    historyDetails:()=>null, loadExternal:async()=>{},
    setFavorite(h, c, add) {
      changes.push([h,add]);
      if (add) state.favorites.set(h+":"+c.native_session_id,c);
      else state.favorites.clear();
    },
    async api(path,body) {
      if (path.startsWith("history?")) return {sessions:[card]};
      const source={id:"example-client",instance_id:"demo",online:true,sessions:[card]};
      if (body) {
        changes.push([path,body.id,body.instance_id,body.native_session_id,body.selected]);
        state.external.set("example",{backend:"alap:example-client",native_session_id:"native",instance_id:"demo"});
      }
      return {instances:[source]};
    }
  });
  return {load,changes,button:()=>get("history-results").children[0].children[1]};
}

for (const [harness,source] of [["codex","vscode"],["codex",{custom:"app"}],["dsh","desktop"],["opencode","local"]]) {
  test(harness+" keeps native source metadata out of adapter selection: "+JSON.stringify(source),async()=>{
    const ui=panel(harness,{source,native_session_id:"native"});
    await ui.load();
    assert.equal(ui.button().textContent,"加入侧栏");
    await ui.button().onclick();
    await ui.button().onclick();
    assert.deepEqual(ui.changes,[[harness,true],[harness,false]]);
  });
}
test("ALAP selection uses the adapter and instance from the catalog", async()=>{
  const ui=panel("alap:example-client",{native_session_id:"native",selected:false});
  await ui.load();
  await ui.button().onclick();
  await ui.button().onclick();
  assert.deepEqual(ui.changes,[true,false].map(selected=>["adapters","example-client","demo","native",selected]));
});
