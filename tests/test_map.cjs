"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
const {ringTitle, layout, visible, expanded, decorate, summary, dashboard, tipPlace} = require("../static/map.js");

function group(n, name = "取り組み") {
  return {name, done:0, total:n, items:Array.from({length:n}, (_, i) => ({
    ref:"hub#" + i, name:"名前", state:"you", owner:"担当", start:null, end:null
  }))};
}

class Node {
  constructor(tag, ns) {
    this.tagName = tag;
    this.namespaceURI = ns;
    this.attrs = {};
    this.events = {};
    this.children = [];
    this.style = {};
    this.classList = {toggle:(k,v) => this[k] = v};
  }
  set innerHTML(_) { throw Error("HTML禁止"); }
  append(child) { this.children.push(child); }
  replaceChildren() { this.children = []; }
  setAttribute(k,v) { this.attrs[k] = String(v); }
  getAttribute(k) { return this.attrs[k]; }
  addEventListener(k,f) { this.events[k] = f; }
  showModal() { this.open = true; }
  close() { this.open = false; this.events.close(); }
  focus() { document.activeElement = this; this.events.focus?.(); }
  contains(node) { return this.all().includes(node); }
  closest() { return this.attrs["data-tip"] == null ? null : this; }
  getBoundingClientRect() {
    const height = this.children.length * 20 || 20;
    return {left:0,top:this.top || 0,bottom:(this.top || 0)+height,width:20,height};
  }
  all() { return [this, ...this.children.flatMap(c => c.all())]; }
}

function setup() {
  const root = new Node("html");
  Object.assign(root, {clientWidth:800, clientHeight:600});
  global.document = {body:new Node("body"), documentElement:root, events:{},
    addEventListener(k,f) { this.events[k] = f; }, elementFromPoint: () => document.under, createElement:t => new Node(t),
    createElementNS:(ns,t) => new Node(t,ns)};
  const nodes = {chart:new Node("div")};
  const get = id => nodes[id] ??= new Node("div");
  const data = {waiting:0, groups:[], source:{status:"ok",last_success:"01-01 13:42"}};
  const draw = dashboard(get);
  return {render:(data,offline,now=Date.parse("2027-01-01T00:00Z")) => draw(data,offline,now), get, data};
}

test("未取得・0件・古い値・接続失敗を区別", () => {
  const {render,get,data} = setup();
  const count = () => get("chart").all().find(n=>n.tagName==="b").textContent;
  render(null,true);
  assert.equal(count(), "—");
  assert.equal(get("notice").textContent, "取得できません");
  render(data);
  assert.equal(count(),0);
  assert.equal(get("notice").textContent,"");
  render(data,true);
  assert.equal(count(),"—");
  assert.equal(get("notice").textContent,"取得に失敗。13:42 時点の図です");
  assert.ok(document.body.stale);
  data.source.status = "stale";
  data.source.reason = "STALE_AGE";
  render(data);
  assert.equal(get("notice").textContent,"13:42 時点の図です");
  data.source.reason = "COMMAND_FAILED";
  render(data);
  assert.equal(get("notice").textContent,"取得に失敗。13:42 時点の図です");
});

test("未来の本人待ちも凡例と同じ you と！で表示", () => {
  const {render,get,data} = setup();
  const g = group(1);
  Object.assign(g.items[0], {start:"2027-01-10",end:"2027-01-10"});
  render({...data,waiting:1,groups:[g]});
  const dot = get("chart").all().find(n => n.attrs.class?.startsWith("dot "));
  assert.equal(dot.attrs.class,"dot you");
  assert.ok(dot.all().some(n => n.textContent === "！"));
  assert.ok(get("legend").all().some(n => n.attrs.class === "icon you"));
  const css = require("node:fs").readFileSync(__dirname + "/../static/map.css","utf8");
  assert.match(css,/--paper: #000;/);
  assert.doesNotMatch(css,/prefers-color-scheme/);
  assert.match(css,/^\.you circle \{[^}]*fill: var\(--amber\)/m);
});

test("文字列をそのまま表示し、選択とフォーカスを保持", () => {
  const {render,get,data} = setup();
  const name = "<img src=x>";
  const g = group(1);
  Object.assign(g.items[0], {name,start:"2027-01-01",end:"2027-01-01"});
  data.groups = [g];
  data.plan = [{date:"2027-01-01",items:[{name,you:true}]}];
  data.active = [{owner:name,works:[name],more:0}];
  const dot = () => get("chart").all().find(n => n.attrs.class?.startsWith("dot "));
  render(data);
  dot().focus();
  dot().events.click();
  const dialog = get("detail");
  const close = dialog.all().find(n => n.textContent === "×");
  render(data);
  assert.ok(dialog.open);
  assert.equal(document.activeElement,close);
  assert.ok(dialog.all().some(n => n.textContent === name));
  assert.ok(dialog.all().some(n => n.textContent === "取得できません"));
  assert.equal(dialog.all().find(n => n.tagName === "a").attrs.href,"https://github.com/morikumaworks/hub/issues/0");
  close.events.click();
  assert.equal(dot(),document.activeElement);
  const day = () => get("plan").children[0].children[1];
  day().events.click();
  render(data);
  assert.ok(dialog.all().some(n => n.textContent === name));
  const out = {target:dialog,clientX:100,clientY:100};
  dialog.events.pointerdown({target:close});
  dialog.events.click(out);
  assert.ok(dialog.open);
  dialog.events.pointerdown(out);
  dialog.events.click(out);
  assert.equal(document.activeElement,day());
  assert.equal(get("tabs").children.length,2);
  dot().events.click();
  assert.ok(dialog.open);
});

test("未取得と空表、日をまたぐ通信失敗", () => {
  const {render,get,data} = setup();
  render({...data,waiting:null,codex_running:1});
  assert.ok(get("schedule").hidden && !get("run").textContent);
  render(data);
  assert.ok(!get("schedule").hidden && !get("run").textContent);
  data.codex_running = 1;
  render(data,true,Date.parse("2027-01-01T15:00Z"));
  assert.ok(!!get("run").textContent);
  assert.equal(get("notice").textContent,"取得に失敗。01-01 13:42 時点の図です");
});

test("吹き出しは画面の端で切れない", () => {
  const size = {width:300,height:60};
  for (const width of [336,1280]) for (const left of [-5,0,150,width-20]) for (const top of [0,40,300,580]) {
    const at = {left,top,width:20,bottom:top+20};
    const p = tipPlace(at,size,width,600);
    assert.ok(p.left >= 8 && p.left+300 <= width-8 && p.top >= 8 && p.top+60 <= 592);
    assert.ok(p.top+60 <= top || p.top >= top+20 || top > 520);
  }
});

test("吹き出しは合わせると出て外すと消え、再描画で消えも残りもしない", () => {
  const {render,get,data} = setup();
  const name = "<b>題</b>";
  const g = group(2);
  Object.assign(g.items[0], {name,start:"2027-01-01",end:"2027-01-01"});
  data.groups = [g];
  data.plan = [{date:"2027-01-01",items:[{name,you:true}]}];
  render(data);
  const box = get("tip");
  const dot = () => get("chart").all().find(n => n.attrs["data-tip"] === "hub#0");
  const text = () => box.children.map(c => c.textContent);
  const over = target => document.events.pointerover({target,clientX:1,clientY:1});
  over(dot());
  assert.equal(box.hidden,false);
  assert.deepEqual(text(),[name,"あなたの番 ・ 担当"]);
  assert.ok(!get("detail").open);
  const old = dot();
  // 再描画の後もカーソルが丸の上なら残る。
  document.elementFromPoint = () => dot();
  render(data);
  assert.notEqual(dot(),old);
  assert.equal(box.hidden,false);
  // 配置が変わってカーソルの下から外れたら消す。
  document.elementFromPoint = () => new Node("div");
  render(data);
  assert.equal(box.hidden,true);
  over(get("plan").children[0]);
  assert.deepEqual(text(),[name,"あなたの番 ・ 担当"]);
  over(new Node("div"));
  assert.equal(box.hidden,true);
  over(dot());
  document.documentElement.events.pointerleave();
  assert.equal(box.hidden,true);
  over(dot());
  data.groups = [];
  data.plan = [];
  render(data);
  assert.equal(box.hidden,true);
});

test("吹き出しはキーボードで選んだときも出て、ほかの丸にも出る", () => {
  const {render,get,data} = setup();
  const g = group(60);
  g.items.slice(0,40).forEach(i => i.state = "done");
  data.groups = [g];
  data.waiting=20;
  render(data);
  const box = get("tip");
  const more = () => get("chart").all().find(n => n.attrs["data-tip"] === "core");
  more().focus();
  assert.notEqual(box.hidden,false);
  // マウスで押した丸は、描き直しても吹き出しを出さない。
  document.events.pointerdown();
  more().focus();
  render(data);
  assert.notEqual(box.hidden,false);
  document.events.keydown({key:"Tab"});
  more().focus();
  assert.equal(box.children.at(-1).textContent,"ほか 14件");
  render(data);
  assert.equal(box.hidden,false);
  document.events.keydown({key:"Escape"});
  assert.equal(box.hidden,true);
  more().focus();
  more().events.blur();
  assert.equal(box.hidden,true);
});

test("スクロールしても対象が見えていれば残り、マウスを外すとキーボードの対象へ戻る", () => {
  const {render,get,data} = setup();
  const g = group(3);
  g.items.forEach((i,n) => i.name = "名前" + n);
  data.groups = [g];
  render(data);
  const box = get("tip");
  const dot = n => get("chart").all().find(x => x.attrs["data-tip"] === "hub#" + n);
  let at = 0;
  const over = target => document.events.pointerover({target,clientX:++at,clientY:1});
  document.elementFromPoint = () => new Node("div");
  document.events.keydown({key:"Tab"});
  dot(0).focus();
  document.events.scroll();
  assert.equal(box.hidden,false);
  over(dot(1));
  assert.equal(box.children[0].textContent,"名前1");
  over(new Node("div"));
  assert.equal(box.children[0].textContent,"名前0");
  dot(0).top = 900;
  document.events.scroll();
  assert.equal(box.hidden,true);
  dot(0).top = 0;
  document.events.scroll();
  assert.equal(box.hidden,false);
  over(dot(2));
  document.elementFromPoint = () => dot(2);
  document.events.scroll();
  assert.equal(box.children[0].textContent,"名前2");
});

test("低い画面では行を減らして残りの件数を出し、長い題は縮める", () => {
  const {render,get,data} = setup();
  const g = group(9);
  g.items.forEach(i => Object.assign(i,{name:"長".repeat(80),start:"2027-01-01",end:"2027-01-01"}));
  data.groups = [g];
  data.plan = [{date:"2027-01-01",items:g.items.map(i => ({name:i.name,you:true}))}];
  render(data);
  const box = get("tip");
  const show = height => {
    document.documentElement.clientHeight = height;
    document.events.pointerover({target:get("plan").children[0],clientX:1,clientY:1});
    return box.children.map(c => c.textContent);
  };
  assert.deepEqual([show(600).length,show(600).at(-1)],[7,"ほか 3件"]);
  assert.deepEqual([show(100).length,show(100).at(-1)],[4,"ほか 6件"]);
  assert.equal(Array.from(show(600)[0].split(" ・ ")[0]).length,40);
  assert.ok(get("plan").children[0].attrs["aria-label"].includes("長".repeat(80)));
});

test("後から操作した方を優先し、対象外を押すとキーボードの吹き出しも消える", () => {
  const {render,get,data} = setup();
  const g = group(3);
  g.items.forEach((i,n) => i.name = "名前" + n);
  data.groups = [g];
  render(data);
  const box = get("tip");
  const dot = n => get("chart").all().find(x => x.attrs["data-tip"] === "hub#" + n);
  const send = (type,target,x) => document.events[type]({target,clientX:x,clientY:1});
  const name = () => box.hidden ? null : box.children[0].textContent;
  document.elementFromPoint = () => dot(0);
  send("pointerover",dot(0),1);
  document.events.keydown({key:"Tab"});
  dot(1).focus();
  assert.equal(name(),"名前1");
  // 同じ座標のままの通知（スクロール・描き直し）では奪わない。
  send("pointerover",dot(2),1);
  document.events.scroll();
  render(data);
  assert.equal(name(),"名前1");
  send("pointermove",dot(0),2);
  assert.equal(name(),"名前0");
  document.elementFromPoint = () => new Node("div");
  send("pointerover",new Node("div"),3);
  assert.equal(name(),"名前1");
  document.events.pointerdown();
  assert.equal(name(),null);
});

test("極端に低い画面でも、丸の状態を省かず名前を縮める", () => {
  const {render,get,data} = setup();
  const g = group(1);
  g.items[0].name = "長".repeat(80);
  data.groups = [g];
  render(data);
  const box = get("tip");
  // 名前は8文字で1行に折り返す。
  box.getBoundingClientRect = () => {
    const height = box.children.reduce((n,c) => n + Math.ceil(c.textContent.length/8)*20, 0);
    return {width:120,height};
  };
  document.documentElement.clientHeight = 60;
  const dot = get("chart").all().find(x => x.attrs["data-tip"] === "hub#0");
  document.events.pointerover({target:dot,clientX:1,clientY:1});
  assert.deepEqual(box.children.map(c => c.textContent),["長".repeat(7) + "…","あなたの番 ・ 担当"]);
});

test("ページとタブを保ち、減ったページを補正する", () => {
  const {render,get,data} = setup();
  Object.assign(get("map"),{clientWidth:340,clientHeight:500});
  data.waiting=300;
  data.groups = Array.from({length:10},(_,k) => {
    const g = group(30);
    g.items.forEach((i,j) => i.ref = "hub#"+(k*30+j));
    return g;
  });
  render(data);
  const pages = get("pages");
  assert.match(pages.children[1].textContent,/！/);
  pages.children[2].events.click();
  const first = () => get("chart").all().find(x => x.attrs.class?.startsWith("dot "));
  first().focus();
  const ref = first().attrs["data-tip"];
  render(data);
  assert.equal(first().attrs["data-tip"],ref);
  assert.equal(document.activeElement,first());
  get("tabs").children[1].events.click();
  render(data);
  assert.equal(document.body.attrs["data-tab"],"plan");
  assert.match(pages.children[1].textContent,/^2\//);
  data.waiting=2;
  data.groups = [group(2)];
  render(data);
  assert.equal(pages.children.length,0);
  assert.equal(get("chart").all().filter(n => n.attrs.class?.startsWith("dot ")).length,2);
});

test("予定の一覧から詳細、古い時刻、空欄、不正な参照", () => {
  const {render,get,data} = setup();
  const g = group(6), date = "2027-01-01";
  g.items[0].ref = "hub#1/other";
  for (const i of g.items) Object.assign(i,{start:date,end:date,goal:"",latest:""});
  data.groups = [g];
  data.plan = [{date,items:g.items}];
  render(data,true);
  get("plan").children[0].children.at(-1).events.click();
  const dialog = get("detail");
  const list = dialog.all().filter(n => n.attrs.class === "task");
  assert.equal(list.length,6);
  list[0].events.click();
  assert.ok(!dialog.all().some(n => n.tagName === "a"));
  for (const value of ["13:42 時点","記載なし","コメントなし"]) {
    assert.ok(dialog.all().some(n => n.textContent === value));
  }
});

test("詳細の更新、失敗、復旧、消失で内容と時点を揃える", () => {
  const {render,get,data} = setup();
  const g = group(1), d = get("detail");
  const has = text => d.all().some(n => n.textContent === text);
  data.groups = [g];
  render(data);
  get("chart").all().find(n => n.attrs.class?.startsWith("dot ")).events.click();
  d.scrollTop = 37;
  d.all().find(n => n.tagName === "a").focus();
  const panel = d.children[0];
  render(null,true);
  assert.ok(has("13:42 時点"));
  assert.equal(d.children[0],panel);
  Object.assign(g.items[0],{owner:"別担当",state:"now",latest:"再開"});
  data.source.last_success = "01-01 14:00";
  render(data);
  assert.ok(has("別担当") && has("いま") && has("再開") && !has("13:42 時点"));
  assert.equal(document.activeElement,d.all().find(n => n.tagName === "a"));
  assert.equal(d.scrollTop,37);
  render(data,true);
  assert.ok(has("14:00 時点"));
  render({...data,groups:[]});
  assert.ok(has("13:42 時点") && has("担当") && has("あなたの番") && !has("再開"));
});

test("予定の戻り先を同日のほか、先頭、更新の順に探す", () => {
  const {render,get,data} = setup();
  const date = "2027-01-01", g = group(6);
  for (const i of g.items) Object.assign(i,{start:date,end:date});
  data.groups = [g];
  const row = () => get("plan").children[0].children;
  for (const n of [5,2,0]) {
    data.plan = [{date,items:g.items}];
    render(data);
    row()[1].events.click();
    data.plan[0].items = n === 5 ? [...g.items.slice(1),g.items[0]] : g.items.slice(1,n+1);
    render(data);
    get("detail").close();
    assert.equal(document.activeElement,n === 5 ? row().at(-1) : n ? row()[1] : get("refresh"));
  }
});

test("予定の空欄に状況を表示", () => {
  const {render,get,data} = setup();
  for (const [input,text] of [[{source:{reason:"NOT_FETCHED"}},"取得中"],[null,"取得できません"],[data,"なし"]]) {
    render(input);
    for (const i of [1]) {
      get("tabs").children[i].events.click();
      assert.equal(get("empty").textContent,text);
    }
  }
});

test("予定一覧も同じ参照にフォーカスを残して更新する", () => {
  const {render,get,data} = setup();
  const date = "2027-01-01", g = group(6), d = get("detail");
  for (const i of g.items) Object.assign(i,{start:date,end:date});
  data.groups = [g];
  data.plan = [{date,items:g.items}];
  render(data);
  get("plan").children[0].children.at(-1).events.click();
  const tasks = () => d.all().filter(n => n.attrs.class === "task");
  tasks()[0].focus();
  g.items[0].name = "変更後";
  g.items.reverse();
  render(data);
  assert.equal(document.activeElement,tasks().at(-1));
  assert.ok(document.activeElement.all().some(n => n.textContent === "変更後"));
});

test("完了と完了だけの輪は予定にも残さず、待ちなしなら矢印も消す", () => {
  const {render,get,data} = setup();
  const g = group(2);
  const date = "2027-01-01";
  Object.assign(g.items[0],{name:"済",state:"done",start:date,end:date});
  Object.assign(g.items[1],{state:"next",after:["hub#0"]});
  data.groups = [g,{name:"終了",items:[g.items[0]]}];
  data.plan = [{date,items:[g.items[0]]}];
  render(data);
  for (const id of ["chart","legend","plan"]) {
    assert.ok(!get(id).all().some(n => /済|終了|完了|→|待つ/.test(n.textContent)));
  }
  assert.equal(get("chart").all().filter(n => n.attrs.class?.startsWith("dot ")).length,1);
  assert.equal(get("chart").all().filter(n=>n.tagName==="path").length,0);
});

test("返事の丸と残り一覧、詳細の前後関係と非表示の番号", () => {
  const {render,get,data} = setup();
  Object.assign(get("map"),{clientWidth:1880,clientHeight:620});
  for (const n of [1,3,8]) {
    const g = group(n);
    g.items[0].ask = "選ぶ";
    data.groups = [g];
    data.waiting = n;
    render(data);
    const core=get("chart").all().find(x=>x.attrs["data-tip"]==="core");
    core.events.click();
    assert.ok(get("detail").all().some(x=>x.textContent==="選ぶ"));
    assert.equal(get("detail").all().filter(x=>x.attrs.class==="task").length,n===1?0:n);
    get("detail").close();
  }
  const g = group(3);
  g.items[0].name = "確認";
  Object.assign(g.items[1],{state:"next",after:["hub#0","hub#99"]});
  Object.assign(g.items[2],{state:"now",after:["hub#0"]});
  data.groups = [g,{name:"別",items:[{ref:"hub#8",name:"公開",state:"next",after:["hub#0"]}]}];
  render(data);
  const nodes = get("chart").all();
  assert.equal(nodes.filter(x => x.attrs.class?.startsWith("dot ")).length,4);
  assert.ok(nodes.some(x => x.attrs.class === "dot now"));
  nodes.find(x => x.attrs["data-tip"] === "hub#1").events.click();
  assert.ok(get("detail").all().some(x => x.textContent === "確認、#99"));
  get("detail").close();
  nodes.find(x=>x.attrs["data-tip"]==="hub#0").events.click();
  for (const label of ["返事のあとに動く人","終わると進む物"])
    assert.ok(get("detail").all().some(x => x.textContent === label));
});

test("初回応答前の予定", () => {
  const {get} = setup();
  for (const b of get("tabs").children.slice(1)) {
    b.events.click();
    assert.equal(get("empty").textContent,"取得中");
  }
});


function sample(sizes) {
  return visible(sizes.map((n,k)=>{
    const g=group(n,"輪"+k);
    g.items.forEach((i,j)=>Object.assign(i,{ref:"hub#"+(100*k+j),state:j<5?"you":"next"}));
    return g;
  }));
}

for (const [w,h] of [[1880,740],[1040,1560],[760,520],[350,600]]) {
  test(w+"×"+h+" の枠内、間隔、全件、再現性、増加時の位置",()=>{
    for (let n=1;n<=10;n++) for (const size of [1,6,15,20,30,0]) {
      const sizes=Array.from({length:n},(_,k)=>size||[1,30,6,20,15][k%5]);
      const groups=sample(sizes), pages=layout(groups,w,h);
      assert.deepEqual(layout(groups,w,h),pages);
      const refs=[];
      for (const page of pages) {
        decorate(page,groups,w,h);
        const dots=page.rings.flatMap(g=>g.dots);
        refs.push(...dots.map(d=>d.item.ref));
        const circles=[page.core,...page.rings,...dots];
        const labels=[];
        circles.forEach((p,k)=>{
          assert.ok(Math.min(p.x,p.y,w-p.x,h-p.y)>=p.r);
          for (const q of circles.slice(k+1))
            assert.ok(Math.hypot(p.x-q.x,p.y-q.y)>=p.r+q.r+8-1e-6);
          if (!p.label) return;
          const {x,y,width}=p.label;
          assert.ok(Math.min(x,w-x)>=width/2 && Math.min(y,h-y)>=13);
          for (const q of circles) assert.ok(Math.hypot(Math.max(0,Math.abs(x-q.x)-width/2),
            Math.max(0,Math.abs(y-q.y)-13))>=q.r);
          for (const l of labels) assert.ok(Math.abs(l.y-y)>=26 || Math.abs(l.x-x)>=(l.width+width)/2);
          labels.push(p.label);
        });
      }
      assert.deepEqual(refs.sort(),groups.flatMap(g=>g.items.map(i=>i.ref)).sort());
      const positions=ps=>Object.fromEntries(ps.flatMap(p=>p.rings.map(g=>[g.group.name,[g.x,g.y]])));
      sizes[0]++;
      assert.deepEqual(positions(layout(sample(sizes),w,h)),positions(pages));
    }
  });
}

// 実装の衝突検査とは別に、描画用の SVG の座標から曲線を復元する。
function* svgSamples(path) {
  const coords=text=>text.split(",").map(Number);
  let start;
  for (const cmd of path.d.split(/ (?=[MLQ])/)) {
    const [first,second]=cmd.slice(1).split(" ").map(coords);
    if (start) for (let k=0;k<=100;k++) {
      const t=k/100,u=1-t;
      const at=i=>second?u*u*start[i]+2*u*t*first[i]+t*t*second[i]:u*start[i]+t*first[i];
      yield {x:at(0),y:at(1)};
    }
    start=second||first;
  }
}

test("前後だけを結ぶ。分岐、合流、鎖、別の輪、別ページ",()=>{
  const groups=sample([20,1]);
  const items=groups.flatMap(g=>g.items);
  items.forEach((i,k)=>{
    i.state=k===1?"now":k===2?"you":"next";
    i.after=k===0?[]:k<=3?["hub#0"]:k===4?["hub#1","hub#2"]:["hub#"+(k-1)];
  });
  const p=layout(groups,1880,740)[0], paths=decorate(p,groups,1880,740);
  assert.equal(paths.filter(x=>x.orange).length,1);
  assert.deepEqual(paths.filter(x=>!x.orange).map(x=>[x.from,x.to]),
    items.flatMap(i=>i.after.map(r=>[r,i.ref])));
  assert.ok(paths.some(x=>x.points.length>3));
  const dots=p.rings.flatMap(g=>g.dots);
  for (const path of paths.filter(x=>!x.faded)) {
    for (const {x,y} of svgSamples(path)) for (const q of [...p.rings,...dots,p.core]) {
      assert.ok(Math.hypot(x-q.x,y-q.y)>=q.r-.001);
      if (q.label) assert.ok(Math.abs(q.label.x-x)>=q.label.width/2 || Math.abs(q.label.y-y)>=13);
    }
    for (let k=1;k<path.points.length;k++) {
      const a=path.points[k-1],b=path.points[k];
      for (let t=0;t<=1;t+=.02) {
        const x=a.x+t*(b.x-a.x),y=a.y+t*(b.y-a.y);
        for (const q of [...p.rings,...dots,p.core]) {
          assert.ok(Math.hypot(x-q.x,y-q.y)>=q.r-.001);
          if (q.label) assert.ok(Math.abs(q.label.x-x)>=q.label.width/2 || Math.abs(q.label.y-y)>=13);
        }
      }
    }
  }
  const pages=layout(groups,350,600);
  assert.ok(pages.flatMap(page=>decorate(page,groups,350,600)).some(x=>!x.orange && !x.to));
  items.forEach(i=>{i.after=[];i.state="next";});
  assert.deepEqual(decorate(layout(groups,1880,740)[0],groups,1880,740),[]);
});

test("拡大と3通りの復帰、説明・詳細の優先順、再描画と消失",()=>{
  const {render,data,get}=setup(),chart=get("chart"),help=get("help"),dialog=get("detail");
  const ring=()=>chart.all().find(n=>n.attrs.class?.startsWith("ring"));
  const esc=()=>document.events.keydown({key:"Escape"});
  data.groups=[group(30,"長".repeat(50))];
  Object.assign(get("map"),{clientWidth:350,clientHeight:600});
  render(data);
  for (const close of [esc,()=>chart.events.click({target:chart}),()=>ring().events.click()]) {
    ring().events.click();
    get("pages").children[2].events.click();
    const dot=()=>chart.all().find(n=>n.attrs.class==="dot you");
    dot().focus();
    help.events.click();
    render(data);
    assert.equal(document.activeElement,dot());
    assert.match(get("pages").children[1].textContent,/^2\//);
    const event={target:dot()};
    event.target.events.click(event);
    document.events.click(event);
    assert.ok(dialog.open);
    assert.equal(help.attrs["aria-expanded"],"false");
    esc();
    dialog.close();
    help.events.click();
    esc();
    assert.equal(help.attrs["aria-expanded"],"false");
    close();
    assert.equal(document.activeElement,ring());
    assert.ok(chart.all().some(n=>n.textContent==="あなた待ち"));
  }
  ring().events.click();
  render({...data,groups:[]});
  assert.ok(!ring());
  for (const [w,h] of [[1880,740],[350,600]]) {
    const pages=expanded(sample([30])[0],w,h);
    assert.equal(pages.length,w===1880?1:4);
    assert.equal(pages.flatMap(p=>p.rings[0].dots).length,30);
    for (const page of pages) {
      const dots=page.rings[0].dots;
      for (const a of dots) for (const b of dots) if (a!==b)
        assert.ok(Math.abs(a.y-b.y)>=26 || Math.abs(a.label.x-b.label.x)>=(a.label.width+b.label.width)/2);
    }
  }
});

test("詳細の句点、文字数、空欄",()=>{
  for (const x of [null,"","先。","あ".repeat(40)]) assert.equal(summary(x),x);
  assert.equal(summary("先。続き"),"先。…");
  assert.equal(summary("😀".repeat(41)),"😀".repeat(39)+"…");
  assert.equal(summary("あ".repeat(39)+"。続き"),"あ".repeat(39)+"。…");
});

test("本人待ち、担当なし、時刻、Codex、予定",()=>{
  const {render,data,get}=setup();
  for (const n of [0,1,5,8,30]) {
    const g=group(n);
    for (const i of g.items) Object.assign(i,{owner:"—",name:"長".repeat(80),start:"2027-01-02",end:"2027-01-02"});
    Object.assign(data,{groups:[g],waiting:n,today:"2027-01-02",codex_running:n?2:0,
      plan:[{date:"2027-01-01",items:[]},{date:"2027-01-02",items:g.items}]});
    render(data);
    assert.equal(get("run").textContent,n?"● Codex 2":"");
    const core=get("chart").all().find(x=>x.attrs.class?.startsWith("core"));
    assert.equal(core.tagName,n?"button":"div");
    if (!n) continue;
    const day=get("plan").children[1];
    assert.equal(day.children[0].attrs.class,"today");
    assert.equal(day.children[0].textContent,"1/2");
    if (n>4) assert.equal(day.children.at(-1).textContent,"＋"+(n-3));
    assert.match(day.children[1].attrs["aria-label"],/取り組み.*長.*あなたの番.*2027-01-02/);
    assert.doesNotMatch(day.children[1].attrs["aria-label"],/—/);
  }
  render({source:{reason:"NOT_FETCHED"}});
  assert.equal(get("notice").textContent,"取得中");
  assert.equal(get("run").textContent,"");
});

test("51件の架空データで1ページ、初期表示150文字以内",()=>{
  const {get,render}=setup(), data=require("./fixtures/map.json");
  assert.equal(data.groups.flatMap(g=>g.items).length,51);
  for (const [clientWidth,clientHeight] of [[1880,740],[1040,1560]]) {
    Object.assign(get("map"),{clientWidth,clientHeight});
    render(data);
    assert.equal(get("pages").children.length,0);
    assert.ok(get("chart").all().some(n=>n.textContent==="無料記事の案"));
    const text="開発状況↻？"+["chart","plan","run","stamp","notice","problems","pages"]
      .flatMap(id=>get(id).all().map(n=>n.textContent??"")).join("");
    assert.ok(Array.from(text.replace(/\s/g,"")).length<=150,text);
  }
});

test("中央、輪、丸、予定を順にネイティブボタンで操作できる",()=>{
  const {get,render,data}=setup(), g=group(1), date="2027-01-01";
  Object.assign(g.items[0],{start:date,end:date});
  render({...data,waiting:1,groups:[g],plan:[{date,items:g.items}]});
  const buttons=()=>[...get("chart").all(),...get("plan").all()].filter(n=>n.tagName==="button");
  assert.deepEqual(buttons().map(n=>n.attrs["data-tip"]),["core","ring:取り組み","hub#0",date+"hub#0"]);
  // Enter と Space のクリック生成はブラウザー標準に任せる。
  for (const button of buttons()) {
    assert.equal(button.events.keydown,undefined);
    assert.ok(button.attrs["aria-label"]);
    assert.equal(typeof button.events.click,"function");
  }
  for (const key of ["Enter"," "]) {
    document.events.keydown({key});
    buttons()[2].focus();
    buttons()[2].events.click();
    assert.ok(get("detail").open);
    get("detail").close();
    assert.equal(document.activeElement,buttons()[2]);
  }
});

test("分岐は親を挟み、完了と循環の辺を除いた入力では矢印を追加しない",()=>{
  const g=group(4);
  g.items.forEach((i,k)=>Object.assign(i,{state:k===3?"done":"next",after:k===1||k===2?["hub#0"]:["hub#3"]}));
  const groups=visible([g]), page=layout(groups,1880,740)[0];
  assert.deepEqual(page.rings[0].dots.map(d=>d.item.ref),["hub#1","hub#0","hub#2"]);
  assert.equal(decorate(page,groups,1880,740).length,2);
  for (const i of groups[0].items) i.after=[];
  assert.equal(decorate(layout(groups,1880,740)[0],groups,1880,740).length,0);
});

test("輪の名前は内側の幅に合わせ、英単語を保って折る",()=>{
  for (const name of ["Apify","変換ツール","運用を直す","記録の引っ越し"])
    assert.deepEqual(ringTitle(name,70).lines,[name]);
  assert.deepEqual(ringTitle("GitHubへ引っ越し",70).lines,["GitHubへ","引っ越し"]);
  const title=ringTitle("長い名前".repeat(10),70);
  assert.ok(title.font>=15 && title.lines.length===2 && title.lines[1].endsWith("…"));
});

test("5〜7輪の配置、またぐ関係、返事の線と名前、件数と状態の変化",()=>{
  for (const [w,h] of [[1880,740],[1040,1560]]) for (let n=5;n<=7;n++) for (const count of [1,2]) {
    const groups=sample([20,15,7,6,3,4,2].slice(0,n));
    groups.forEach((g,j)=>g.items.forEach((i,k)=>{
      i.state=!j && k<count?"you":"next";
      i.name="無料記事の案";
    }));
    groups.at(-1).items[0].after=["hub#100"];
    groups[2].items[1].after=["hub#200"];
    const page=layout(groups,w,h)[0],paths=decorate(page,groups,w,h);
    const {rings,core}=page;
    const dist=(a,b)=>Math.hypot(a.x-b.x,a.y-b.y);
    assert.ok(dist(rings[1],rings.at(-1))<=Math.min(...rings.filter(r=>r!==rings[1]).map(r=>dist(rings[1],r)))+.01);
    assert.equal(paths.filter(p=>p.orange).length,count);
    assert.equal(paths.find(p=>p.from==="hub#200").points.length,2);
    const dots=rings.flatMap(r=>r.dots);
    for (const path of paths) {
      assert.ok(!path.faded,path.d);
      if (path.orange) assert.match(path.d,/^M[^LQ]+[LQ][^LQ]+$/);
      for (const p of svgSamples(path)) for (const o of [core,...rings,...dots]) {
        assert.ok(dist(p,o)>=o.r-.001);
        if (o.label) assert.ok(Math.abs(p.x-o.label.x)>=o.label.width/2 || Math.abs(p.y-o.label.y)>=13);
      }
    }
    groups[0].items.pop();
    groups[0].items[0].state="now";
    const coords=p=>p.rings.map(r=>[r.x,r.y]);
    assert.deepEqual(coords(layout(groups,w,h)[0]),coords(page));
  }
});

test("隠れた図はページを保持し、拡大から戻るとき輪の移動に追従",()=>{
  const {render,get,data}=setup(),chart=get("chart");
  Object.assign(chart,{clientWidth:350,clientHeight:600});
  data.groups=sample([1,1,1,1,1]);
  render(data);
  get("pages").children[2].events.click();
  chart.clientWidth=chart.clientHeight=0;
  get("tabs").children[1].events.click();
  Object.assign(chart,{clientWidth:350,clientHeight:600});
  get("tabs").children[0].events.click();
  const ring=()=>chart.all().find(x=>x.attrs["data-tip"]==="ring:輪2");
  ring().events.click();
  data.groups.splice(0,2);
  render(data);
  chart.events.click({target:chart});
  assert.ok(ring());
  assert.equal(document.activeElement,ring());
  assert.match(get("pages").children[1].textContent,/^1\//);
});

test("返事の名前は丸の近くで12文字に収め、拡大時の別の輪への矢印は直線",()=>{
  const groups=sample([3,2]);
  const item=groups[0].items[0];
  item.name="あ".repeat(13);
  for (const i of groups.flatMap(g=>g.items)) if (i!==item) i.state="next";
  groups[1].items[0].after=[item.ref];
  const page=layout(groups,1880,740)[0];
  decorate(page,groups,1880,740);
  const dot=page.rings[0].dots[0],label=dot.label;
  assert.equal(label.text,"あ".repeat(11)+"…");
  assert.ok(Math.hypot(Math.max(0,Math.abs(label.x-dot.x)-label.width/2),
    Math.max(0,Math.abs(label.y-dot.y)-13))<=dot.r+10);
  for (const group of groups) {
    const zoom=expanded(group,1880,740)[0],paths=decorate(zoom,groups,1880,740);
    assert.equal(paths.length,1);
    assert.match(paths[0].d,/^M[^LQ]+L[^LQ]+$/);
  }
});

test("返事が多くても、線は中央の丸を通り抜けて回り込まない",()=>{
  const {groups}=structuredClone(require("./fixtures/map.json"));
  let left=8;
  for (const g of groups) for (const i of g.items.slice(0,2)) if (left-->0) i.state="you";
  const shown=visible(groups);
  for (const [w,h] of [[1880,740],[1040,1560]]) {
    const page=layout(shown,w,h)[0],paths=decorate(page,shown,w,h);
    assert.ok(paths.filter(p=>p.orange).length>=8);
    for (const path of paths) for (const p of svgSamples(path)) {
      assert.ok(Math.hypot(p.x-page.core.x,p.y-page.core.y)>=page.core.r-1,path.d);
    }
  }
});

test("つながりが極端に多くても線の探索を打ち切り、全部の線を返す",()=>{
  const groups=visible(Array.from({length:10},(_,a)=>({name:"輪"+a,items:Array.from({length:30},(_,b)=>({
    ref:"hub#"+(a*30+b+1),name:"作業"+b,state:"next",owner:"—",
    after:a?Array.from({length:10},(_,k)=>"hub#"+((a-1)*30+(b+k)%30+1)):[]}))})));
  const page=layout(groups,3000,1600)[0],paths=decorate(page,groups,3000,1600);
  const shown=new Set(page.rings.flatMap(r=>r.dots.map(d=>d.item.ref)));
  const links=groups.flatMap(g=>g.items.flatMap(i=>i.after.filter(r=>shown.has(r)||shown.has(i.ref))));
  assert.equal(paths.length,links.length);
  assert.ok(paths.every(p=>p.d && !p.d.includes("NaN")));
});

test("英数字の返事の名前は、文字の幅に合わせて丸の近くに置く",()=>{
  const groups=sample([1]);
  Object.assign(groups[0].items[0],{name:"Apify",state:"you"});
  const page=layout(groups,1880,740)[0];
  decorate(page,groups,1880,740);
  assert.ok(page.rings[0].dots[0].label.width<70);
});
