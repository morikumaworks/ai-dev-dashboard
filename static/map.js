"use strict";

const states = {you:"あなたの番", now:"いま", next:"次（始められる）", wait:"前の終わりを待つ"};
const shortRef = ref => ref.replace(/^hub#/, "#");

function visible(groups) {
  const done = new Set(groups.flatMap(g => g.items.filter(i => i.state === "done").map(i => i.ref)));
  const result = groups.map(g => ({name:g.name, items:g.items.filter(i => i.state !== "done").map(i => {
    const after = (i.after || []).filter(r => !done.has(r));
    const state = after.length && i.state === "next" ? "wait" : i.state;
    return {...i, group:g.name, after, state, moves:[]};
  })})).filter(g => g.items.length);
  const all = result.flatMap(g => g.items);
  const index = new Map(all.map(i => [i.ref,i]));
  for (const i of all) {
    i.needs = i.after.map(r => index.get(r)?.name || shortRef(r));
    for (const r of i.after) index.get(r)?.moves.push(i.name);
  }
  return result;
}

function summary(value) {
  if (!value) return value;
  const chars = Array.from(value), end = chars.indexOf("。")+1;
  return end && end <= 40 ? chars.slice(0,end).join("") + (end < chars.length ? "…" : "") : brief(value,40);
}

function ordered(items) {
  const seen = new Set(), rank = Object.keys(states);
  const children = new Map(items.map(i=>[i.ref,[]]));
  for (const i of items) for (const ref of i.after) children.get(ref)?.push(i);
  function visit(i) {
    if (seen.has(i)) return [];
    seen.add(i);
    const kids = children.get(i.ref).filter(k=>!seen.has(k));
    const left = kids.length > 1 ? visit(kids.shift()).reverse() : [];
    return [...left,i,...kids.flatMap(visit)];
  }
  const sorted = [...items].sort((a,b)=>rank.indexOf(a.state)-rank.indexOf(b.state));
  return [...sorted.filter(i=>!i.after.some(r=>children.has(r))),...sorted].flatMap(visit);
}

const tau = 2*Math.PI;
const polar = (p,r,a) => ({x:p.x+r*Math.cos(a),y:p.y+r*Math.sin(a)});
const distance = (a,b) => Math.hypot(a.x-b.x,a.y-b.y);
const angle = (a,b) => Math.atan2(b.y-a.y,b.x-a.x);
const chunks = (items,n) => Array.from({length:Math.ceil(items.length/n)},(_,k)=>items.slice(k*n,k*n+n));

function expanded(group,w,h) {
  const wide = w>=740 && h>=440;
  const rows = Math.floor((h-(wide?32:166))/44);
  return chunks(ordered(group.items),rows*(wide?2:1)).map(items=>{
    const ring = {group,x:w/2,y:wide?h/2:78,r:wide?Math.min(h*.25,w*.15):67,dots:[]};
    const half = wide ? Math.ceil(items.length/2) : items.length;
    items.forEach((item,k)=>{
      const sign = k<half ? 1 : -1, n = sign>0 ? half : items.length-half;
      const t = ((sign>0?k:items.length-1-k)+.5)/n;
      const y = wide ? 16+t*(h-32) : 166+t*(h-166);
      const x = wide ? w/2+sign*Math.min(w*.29,(h/2-16)*1.25)*Math.sqrt(1-(2*t-1)**2) : 45;
      const width = (sign>0?w-x:x)-34;
      ring.dots.push({item,x,y,r:17,label:{x:x+sign*(26+width/2),y,width,sign}});
    });
    return {rings:[ring]};
  });
}

// 枠の距離だけで評価し、各回で最も改善する交換を選ぶ。
function assignSlots(batch,slots) {
  const owner=new Map(batch.flatMap((g,k)=>g.items.map(i=>[i.ref,k])));
  const links=new Set();
  batch.forEach((g,k)=>{
    for (const i of g.items) for (const ref of i.after) {
      const j=owner.get(ref);
      if (j!=null && j!==k) links.add(Math.min(j,k)*batch.length+Math.max(j,k));
    }
  });
  const edges=[...links].sort((a,b)=>a-b).map(n=>[Math.floor(n/batch.length),n%batch.length]);
  // 1組なら両端の全候補を比較できる。等距離ならデータ順を最も保つ配置にする。
  if (edges.length===1) {
    const [a,b]=edges[0];
    let best=Infinity,changes=Infinity,order;
    for (let i=0;i<slots.length;i++) for (let j=i+1;j<slots.length;j++) {
      const score=distance(slots[i],slots[j]);
      const moves=Math.abs(a-i)+Math.abs(b-j);
      if (score>best || (score===best && moves>=changes)) continue;
      best=score;
      changes=moves;
      order=slots.filter((_,k)=>k!==i && k!==j);
      order.splice(a,0,slots[i]);
      order.splice(b,0,slots[j]);
    }
    slots.splice(0,slots.length,...order);
    return;
  }
  const cost=()=>edges.reduce((sum,[i,j])=>sum+distance(slots[i],slots[j]),0);
  const swap=(i,j)=>{[slots[i],slots[j]]=[slots[j],slots[i]];};
  let best=cost();
  for (let round=0;round<10 && best;round++) {
    let choice;
    for (let j=batch.length-1;j>0;j--) for (let i=j-1;i>=0;i--) {
      swap(i,j);
      const score=cost();
      if (score<best-1e-6) {best=score;choice=[i,j];}
      swap(i,j);
    }
    if (!choice) break;
    swap(...choice);
  }
}

function layout(groups,w,h) {
  const landscape = w>=h, long = Math.max(w,h), short = Math.min(w,h);
  const small = long<1200 || short<500, r = small?14:17;
  const core = {x:w/2,y:h/2,r:small?51:100};
  const side = long/2-core.r-10;
  const cols = Math.max(1,Math.floor(side/326)), rows = Math.max(1,Math.floor(short/326));
  const cell = Math.min(side/cols,short/rows);
  const max = cell/2-r-7;
  const capacity = Math.floor(Math.PI/Math.asin((r+4.1)/max));
  const pages = [];
  for (const batch of chunks(groups,2*cols*rows)) {
    const slots=batch.map((_,k)=>{
      const j=Math.floor(k/2), count=Math.ceil((batch.length-k%2)/2);
      const down=Math.min(rows,count,Math.max(2,Math.ceil(count/cols)));
      const across=Math.ceil(count/down), col=Math.floor(j/down);
      const length=Math.min(down,count-col*down);
      const inset=Math.min(80,side-cell*across);
      const u=long/2+(k%2?1:-1)*(core.r+10+inset+(side-inset)*(col+.5)/across);
      const v=short*(j%down+.5)/length;
      return landscape?{x:u,y:v}:{x:v,y:u};
    });
    assignSlots(batch,slots);
    const parts = batch.map(g=>chunks(ordered(g.items),capacity));
    for (let layer=0;layer<Math.max(...parts.map(p=>p.length));layer++) {
      const rings = [];
      batch.forEach((group,k)=>{
        const items = parts[k][layer];
        if (!items) return;
        const n = items.length;
        const orbit = Math.min(max,Math.max(98,n*8.6,n>1?(r+4.1)/Math.sin(Math.PI/n):0));
        rings.push({group,items,...slots[k],r:orbit-r-11,orbit,dots:[]});
      });
      for (const g of rings) {
        let pin = g.items.find(i=>i.state==="you"), target = core;
        if (!pin) for (const i of g.items) {
          const other = rings.find(o=>o!==g && o.items.some(j=>i.after.includes(j.ref)||j.after.includes(i.ref)));
          if (other) { pin=i; target=other; break; }
        }
        const n=g.items.length, min=2*Math.asin((r+4.05)/g.orbit);
        const linked=g.items.map((i,k)=>{
          const j=g.items[(k+1)%n];
          return i.after.includes(j.ref)||j.after.includes(i.ref);
        });
        if (n===2) linked[1]=false;
        const m=linked.filter(Boolean).length;
        // 少数の丸でも、弦が輪の中を横切らない角度に抑える。
        const limit=2*Math.acos((g.r+6)/g.orbit);
        const step=m && m<n?Math.min(limit,1.5*tau/(n+.5*m),(tau-(n-m)*min)/m):tau/n;
        let t=0;
        const angles=linked.map(edge=>{
          const a=t;
          t+=edge?step:(tau-m*step)/(n-m);
          return a;
        });
        const turns=angles.filter((_,k)=>g.items[k].state==="you");
        const mean=f=>turns.reduce((sum,a)=>sum+f(a),0);
        const x=mean(Math.cos),y=mean(Math.sin);
        const offset=Math.hypot(x,y)>1e-8?Math.atan2(y,x):angles[g.items.indexOf(pin)];
        const base=pin?angle(g,target)-offset:-Math.PI/2;
        g.dots=g.items.map((item,k)=>({item,r,...polar(g,g.orbit,base+angles[k])}));
      }
      pages.push({core,rings});
    }
  }
  return pages.length?pages:[{core,rings:[]}];
}

function decorate(page,groups,w,h) {
  const {core,rings} = page;
  const dots = rings.flatMap(g=>g.dots);
  const obstacles = [...rings,...dots,...(core?[core]:[])];
  const labels = core?[]:dots.map(d=>d.label).filter(Boolean);
  const within = (p,pad) => Math.min(p.x,w-p.x,p.y,h-p.y)>=pad;
  const turns=dots.filter(d=>d.item.state==="you");
  if (core) for (const d of turns) {
    delete d.label;
    const text=brief(d.item.name,12);
    const width=textWidth(text,.65)*18+4;
    const positions=[];
    for (const sign of [1,-1]) {
      for (const dy of [0,20,-20,26,-26]) positions.push([sign*(width/2+d.r+6),dy]);
      for (const dx of [0,width/2,-width/2]) positions.push([dx,sign*(d.r+19)]);
      for (const dx of [1,-1]) positions.push([dx*(width/2+17),sign*(d.r===14?29:30)]);
    }
    // 中央への直線を空けられる候補を優先する。
    for (const [dx,dy] of positions) {
      const x=d.x+dx,y=d.y+dy;
      if (x<width/2 || x>w-width/2 || y<15 || y>h-15) continue;
      if (obstacles.some(p=>Math.hypot(Math.max(0,Math.abs(x-p.x)-width/2),
        Math.max(0,Math.abs(y-p.y)-13))<p.r+6)) continue;
      if (labels.some(p=>Math.abs(x-p.x)<(p.width+width)/2+5 && Math.abs(y-p.y)<30)) continue;
      d.label={x,y,width,text};
      if (turns.every(dot=>{
        const t=angle(dot,core),sx=Math.sin(t),sy=Math.cos(t);
        return Math.abs((x-dot.x)*sx-(y-dot.y)*sy)>width/2*Math.abs(sx)+20;
      })) break;
    }
    if (d.label) labels.push(d.label);
  }
  // 名前を小さな円の列で覆い、線分からの最短距離を調べる。
  const blocks = obstacles.concat(labels.flatMap(l=>Array.from({length:Math.ceil(l.width/12)+1},
    (_,k)=>({x:l.x-l.width/2+k*l.width/Math.ceil(l.width/12),y:l.y,r:15}))));
  // 短い曲線区間では近くの障害物だけを検査する。
  const size=80,cols=Math.ceil(w/size)+2;
  const grid=Array.from({length:cols*(Math.ceil(h/size)+2)},()=>[]);
  for (const o of blocks) {
    const r=o.r+4;
    for (let y=Math.max(0,Math.floor((o.y-r)/size));y<=(o.y+r)/size;y++)
      for (let x=Math.max(0,Math.floor((o.x-r)/size));x<=(o.x+r)/size;x++)
        grid[y*cols+x].push(o);
  }
  let waypoints,coreEnds;
  // つながりが極端に多いときは探索を打ち切り、残りは薄い直線にする。
  let budget=60000;
  const paths = [];
  const xy=p=>p.x+","+p.y;
  const mix=(a,b,t)=>({x:a.x+(b.x-a.x)*t,y:a.y+(b.y-a.y)*t});
  // SVG と衝突検査用の標本を同じ制御点から作る。
  function curve(a,b,via,round) {
    const first=polar(a,a.r,angle(a,via[0]||b));
    const last=polar(b,b.r,angle(b,via.at(-1)||a));
    const points=[first];
    let d="M"+xy(first), length=0;
    function add(q) {
      length+=distance(points.at(-1),q);
      points.push(q);
    }
    function line(q) {d+=" L"+xy(q);add(q);}
    for (const [k,c] of via.entries()) {
      const prev=via[k-1]||first,next=via[k+1]||last;
      let end=last;
      if (round) {
        const cut=Math.min(64,distance(prev,c)/2,distance(next,c)/2);
        line(polar(c,cut,angle(c,prev)));
        end=polar(c,cut,angle(c,next));
      }
      const start=points.at(-1);
      d+=" Q"+xy(c)+" "+xy(end);
      const n=Math.max(6,Math.ceil(Math.sqrt(distance(c,mix(start,end,.5))*2)));
      for (let j=1;j<=n;j++) {
        const t=j/n;
        add(mix(mix(start,c,t),mix(c,end,t),t));
      }
    }
    if (!via.length || round) line(last);
    return {points,d,length};
  }
  function route(a,b,orange=false,ring=null) {
    function clear(p,q,ignoreA=a,ignoreB=b) {
      budget--;
      const x=q.x-p.x,y=q.y-p.y,len=x*x+y*y||1;
      const left=Math.max(0,Math.floor(Math.min(p.x,q.x)/size));
      const top=Math.max(0,Math.floor(Math.min(p.y,q.y)/size));
      const right=Math.max(p.x,q.x)/size,bottom=Math.max(p.y,q.y)/size;
      for (let row=top;row<=bottom;row++) for (let col=left;col<=right;col++)
      for (const o of grid[row*cols+col]||[]) {
        if (o===ignoreA || o===ignoreB) continue;
        const r=o.r+4,dx=o.x-p.x,dy=o.y-p.y;
        if (dx<Math.min(0,x)-r || dx>Math.max(0,x)+r ||
            dy<Math.min(0,y)-r || dy>Math.max(0,y)+r) continue;
        const t=Math.max(0,Math.min(1,(dx*x+dy*y)/len));
        if ((t*x-dx)**2+(t*y-dy)**2<=r*r) return false;
      }
      return true;
    }
    const direct=curve(a,b,[]);
    let best=clear(a,b)?direct:null;
    function tryPath(via,round=false) {
      if (!round && !clear(a,polar(a,a.r+6,angle(a,via[0])))) return;
      const path=curve(a,b,via,round);
      if (best && best.length<=path.length) return;
      const ps=path.points;
      for (let k=1;k<ps.length;k++) {
        if (!within(ps[k],2) || !clear(ps[k-1],ps[k])) return;
        // 出入り口の区間を除き、点と点の間でも両端の丸を通り抜けない。
        for (const [o,end] of [[a,1],[b,ps.length-1]]) {
          const p=ps[k-1],q=ps[k],x=q.x-p.x,y=q.y-p.y;
          const t=Math.max(0,Math.min(1,((o.x-p.x)*x+(o.y-p.y)*y)/(x*x+y*y||1)));
          if (k!==end && distance(o,mix(p,q,t))<o.r) return;
        }
      }
      best=path;
    }
    const search=budget>0 && a.r && b.r;
    if (!best && search && ring?.orbit) {
      const start=angle(ring,a),delta=angle(ring,b)-start;
      const arc=Math.atan2(Math.sin(delta),Math.cos(delta));
      const n=Math.max(2,Math.ceil(Math.abs(arc)*ring.orbit/36));
      for (const gap of [27,36,48]) {
        const radius=ring.orbit+gap+Math.abs(arc)*6;
        const via=Array.from({length:n+1},(_,k)=>
          polar(ring,radius,start+arc*(.08+.84*k/n)));
        tryPath(via,true);
      }
    }
    if (!best && search) {
      const mid=mix(a,b,.5),normal=angle(a,b)+Math.PI/2;
      for (let offset=24;offset<Math.min(2*Math.max(w,h),distance(a,b)*1.5+140) && !best;offset+=orange && turns.length>8?96:32) {
        for (const sign of [1,-1]) {
          for (const t of (turns.length>8 || dots.length>100?[.5]:[.5,.2,.8])) {
            const c=polar(mix(a,b,t),sign*offset,normal);
            if (within(mix(mid,c,.5),3)) tryPath([c]);
          }
        }
      }
    }
    if (!best && search && !ring) {
      if (!waypoints) {
        waypoints=[];
        for (const g of rings.concat(core?[core]:[])) for (let k=0;k<16;k++) {
          const p=polar(g,(g.orbit||g.r)+38,k*tau/16);
          if (within(p,5) && blocks.every(o=>distance(p,o)>o.r+4)) waypoints.push(p);
        }
      }
      const starts=waypoints.filter(p=>clear(a,p));
      const ends=orange?(coreEnds??=waypoints.filter(p=>clear(b,p,null,b))):waypoints.filter(p=>clear(b,p));
      for (const p of starts) if (ends.includes(p)) tryPath([p],true);
      for (const p of starts) for (const q of ends) {
        if (p!==q && (!best || distance(a,p)+distance(p,q)+distance(q,b)-a.r-b.r-256<best.length) && clear(p,q)) tryPath([p,q],true);
      }
    }
    paths.push({...best||direct,orange,faded:!best,from:a.item?.ref,to:b.item?.ref});
  }
  const byRef = new Map(dots.map(d=>[d.item.ref,d]));
  for (const g of rings) for (const d of g.dots) {
    if (core && d.item.state==="you") route(d,core,true);
  }
  for (const group of groups) for (const i of group.items) for (const ref of i.after) {
    const a=byRef.get(ref), b=byRef.get(i.ref);
    if (!a && !b) continue;
    const ring=rings.find(g=>g.dots.includes(a||b));
    if (a && b) route(a,b,false,ring.dots.includes(b)?ring:null);
    else {
      const d=a||b;
      const start=angle(ring,d);
      const options=[0,1,-1,2,-2,3,-3,4].map(k=>polar(d,d.r+24,start+k*tau/8));
      const end={...options.find(p=>within(p,5) && blocks.every(o=>distance(o,p)>o.r+3))
        || options.find(p=>within(p,5)),r:0};
      route(a||end,b||end);
    }
  }
  return paths;
}

function tip(i) {
  return [i.name,[states[i.state],i.owner==="—"?"":i.owner,
    i.needs.length?"待ち "+i.needs.join("、"):"",
    i.moves.length?"終わると進む "+i.moves.join("、"):""].filter(Boolean).join(" ・ ")];
}

function brief(name, length) {
  const chars = Array.from(name);
  return chars.length > length ? chars.slice(0, length - 1).join("") + "…" : name;
}

const textWidth = (s,latin) => Array.from(s).reduce((n,c)=>n+(/[ -~]/.test(c)?latin:1),0);

function ringTitle(name,r) {
  const width=s=>textWidth(s,.55);
  const chars=Array.from(name);
  const halfCount=r<67?14.4:22.8;
  const chord=y=>2*Math.sqrt(Math.max(0,(r-(r<67?4:7))**2-y*y));
  for (let font=18;font>=15;font--) {
    if (width(name)*font<=chord(halfCount+.6*font)) return {font,lines:[name]};
  }
  for (let font=18;font>=15;font--) {
    let lines,score=Infinity;
    for (let k=1;k<chars.length-1;k++) {
      if (/[a-z0-9]/i.test(chars[k-1]) && /[a-z0-9]/i.test(chars[k])) continue;
      const a=chars.slice(0,k).join(""),b=chars.slice(k).join("");
      const diff=Math.abs(width(a)-width(b));
      if (diff<score && width(a)*font<=chord(halfCount) &&
          width(b)*font<=chord(halfCount+1.2*font)) {lines=[a,b];score=diff;}
    }
    if (lines) return {font,lines};
  }
  const lines=[];
  for (const y of [halfCount,halfCount+18]) {
    let line="";
    while (chars.length && (width(line+chars[0])+(lines.length?1:0))*15<=chord(y)) line+=chars.shift();
    if (!lines.length && /[a-z0-9]$/i.test(line) && /^[a-z0-9]/i.test(chars[0]||"")) {
      const word=line.match(/[a-z0-9]+$/i)[0];
      if (word===line) return {font:15,lines:[line.slice(0,-2)+"…"]};
      chars.unshift(...word);
      line=line.slice(0,-word.length);
    }
    lines.push(line+(lines.length?"…":""));
  }
  return {font:15,lines};
}

function tipPlace(at, size, width, height) {
  const fit = (value, room) => Math.max(8, Math.min(value, room - 8));
  const above = at.top - size.height - 8;
  return {left: fit(at.left + at.width/2 - size.width/2, width - size.width),
    top: fit(above >= 8 ? above : at.bottom + 8, height - size.height)};
}

function stamp(data, now) {
  const time = data?.source?.last_success;
  if (!time) return "";
  const today = new Date(now + 9*3600000).toISOString().slice(5,10);
  return time.startsWith(today) ? time.slice(-5) : time;
}

function notice(data, offline, now) {
  if (!offline && data?.source?.reason === "NOT_FETCHED") return "取得中";
  if (data?.waiting == null) return "取得できません";
  if (!offline && data.source.status !== "stale") return "";
  const prefix = !offline && data.source.reason === "STALE_AGE" ? "" : "取得に失敗。";
  return prefix + stamp(data, now) + " 時点の図です";
}

function describe(group, item) {
  const period = item.start === item.end ? item.start : item.start + "〜" + item.end;
  return [group + "：" + item.name, states[item.state], item.owner==="—"?"":item.owner, period || "予定なし"].filter(Boolean).join(" ・ ");
}

function element(parent, tag, text, attrs = {}) {
  const svg = "http://www.w3.org/2000/svg";
  const node = tag === "svg" || parent.namespaceURI === svg
    ? document.createElementNS(svg, tag) : document.createElement(tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  if (text != null) node.textContent = text;
  parent.append(node);
  return node;
}

function dashboard(get) {
  const chart = get("chart");
  const controls = new Map();
  const tips = new Map();
  const box = get("tip");
  let selected, pointer, hovered, focused, latest, keyboard = false, drawing = false;
  const dialog = get("detail");
  let page = 0, redraw, staleTime, timeNode, outside;
  let opened, current, list, timestamp, tabName = "map";
  for (const [tab,label] of [["map","図"],["plan","予定"]]) {
    const button = element(get("tabs"),"button",label,{"aria-pressed":tab === "map"});
    button.addEventListener("click", () => {
      tabName = tab;
      document.body.setAttribute("data-tab",tab);
      for (const b of get("tabs").children) b.setAttribute("aria-pressed",b === button);
      if (redraw) redraw();
      else get("empty").textContent = tab === "map" ? "" : "取得中";
    });
  }
  function showTip() {
    if (dialog.open) return;
    // 後から操作した方を先に出し、なければもう一方を出す。
    const key = (latest === "focus" ? [focused, hovered] : [hovered, focused])
      .find(k => controls.has(k));
    const node = controls.get(key);
    const view = document.documentElement;
    const at = node?.getBoundingClientRect();
    // 画面の外へ流れた対象には出さない。
    box.hidden = !node || at.bottom < 0 || at.top > view.clientHeight;
    if (box.hidden) return;
    const items = tips.get(key);
    if (!items) { box.hidden=true; return; }
    // 入りきらなければ件数を減らし、最後の1件は名前を縮める。状態は省かない。
    const plans = [];
    for (let n = Math.min(items.length, 6); n > 0; n--) plans.push([n, 40]);
    let size;
    for (const [n, length] of [...plans, [1, 20], [1, 8]]) {
      box.replaceChildren();
      for (const [name, state] of items.slice(0, n)) {
        const parts = state ? [brief(name, length), state] : [name];
        for (const line of items.length > 1 ? [parts.join(" ・ ")] : parts) element(box, "div", line);
      }
      if (n < items.length) element(box, "div", "ほか " + (items.length - n) + "件");
      size = box.getBoundingClientRect();
      if (size.height <= view.clientHeight - 16) break;
    }
    const {left, top} = tipPlace(at, size, view.clientWidth, view.clientHeight);
    box.style.left = left + "px";
    box.style.top = top + "px";
  }
  function hover(target) {
    hovered = target?.closest?.("[data-tip]")?.getAttribute("data-tip");
    showTip();
  }
  // スクロールと描き直しでは、カーソルの下にある物を見直す。
  function checkTip() {
    hover(pointer && document.elementFromPoint(...pointer));
  }
  // 描き直しで丸が入れ替わっても残らないよう、文書で受ける。
  function movePointer(e) {
    // スクロールで丸が下に来ただけのときは、マウスを動かしたと数えない。
    if (pointer?.[0] !== e.clientX || pointer[1] !== e.clientY) latest = "pointer";
    pointer = [e.clientX, e.clientY];
    hover(e.target);
  }
  document.addEventListener("pointerover", movePointer);
  document.addEventListener("pointermove", movePointer);
  document.documentElement.addEventListener("pointerleave", () => {
    pointer = null;
    hover(null);
  });
  document.addEventListener("scroll", checkTip, true);
  document.addEventListener("pointerdown", () => {
    keyboard = false;
    focused = null;
    showTip();
  }, true);
  document.addEventListener("keydown", e => {
    keyboard = true;
    if (e.key === "Escape") {
      if (!dialog.open) {
        if (!legend.hidden) { explain(false); help.focus(); }
        else if (zoom) toggle(zoom);
      }
      pointer = focused = null;
      hover(null);
    }
  }, true);
  function backdrop(e) {
    const r = dialog.getBoundingClientRect();
    return e.target === dialog && (e.clientX < r.left || e.clientX > r.left+r.width ||
      e.clientY < r.top || e.clientY > r.bottom);
  }
  dialog.addEventListener("pointerdown", e => outside = backdrop(e));
  dialog.addEventListener("click", e => {
    if (outside && backdrop(e)) dialog.close();
    outside = false;
  });
  dialog.addEventListener("close", () => {
    const day = selected?.slice(0,10);
    const target = controls.get(selected) || controls.get(day+"more") ||
      controls.get(day)?.children[1] || get("refresh");
    target.focus({preventScroll:true});
    selected = timeNode = null;
  });
  function task(parent,item) {
    const b = element(parent,"button",null,{class:"task"});
    icon(b,item.state);
    element(b,"span",item.name);
    return b;
  }
  function open(item, time = timestamp, label = staleTime) {
    opened = {item:structuredClone(item),time};
    show(item,time,label,false);
  }
  function show(item,time,label,update) {
    const content = JSON.stringify(item);
    const unchanged = update && current.content === content;
    current = {content,time,label};
    if (unchanged) {
      timeNode.textContent = label;
      return;
    }
    const active = document.activeElement;
    const scroll = dialog.scrollTop;
    let target;
    box.hidden = true;
    focused = hovered = pointer = null;
    dialog.replaceChildren();
    const panel = element(dialog,"div",null,{class:"box"});
    const header = element(panel,"header");
    element(header,"h2",item.name,{id:"dt"});
    const close = element(header,"button","×",{"aria-label":"閉じる"});
    close.addEventListener("click", () => dialog.close());
    timeNode = element(panel,"small",label);
    if (item.items) {
      for (const i of item.items) {
        const button = task(panel,i);
        if (item.asks && i.ask && i.ask!==i.name) element(button,"span",i.ask);
        button.setAttribute("data-ref",i.ref);
        if (active?.getAttribute("data-ref") === i.ref) target = button;
        button.addEventListener("click", () => open(i,current.time,current.label));
      }
    } else {
      const dl = element(panel,"dl");
      function row(label,value) {
        element(dl,"dt",label);
        return element(dl,"dd",value);
      }
      const state = row("状態");
      state.setAttribute("class","state");
      icon(state,item.state);
      element(state,"span",states[item.state]);
      row(item.state === "you" ? "返事のあとに動く人" : "担当",item.owner);
      if (item.ask) row("返事",item.ask);
      if (item.needs.length) row("待っている物",item.needs.join("、"));
      if (item.moves.length) row("終わると進む物",item.moves.join("、"));
      row("予定日",!item.start ? "予定なし" : item.start === item.end ? item.start : item.start+"〜"+item.end);
      row("目的",item.goal === "" ? "記載なし" : summary(item.goal) ?? "取得できません");
      row("最新",item.latest === "" ? "コメントなし" : summary(item.latest) ?? "取得できません");
      const match = typeof item.ref === "string" &&
        /^(hub|csv-check|note-content|japanese-pdf-extractor)#(\d+)$/.exec(item.ref);
      if (match) target = element(panel,"a","GitHub で開く",{
        href:"https://github.com/morikumaworks/"+match[1]+"/issues/"+match[2],
        target:"_blank",rel:"noopener noreferrer"});
    }
    if (!dialog.open) dialog.showModal();
    if (!item.items && active?.tagName?.toLowerCase() !== "a") target = null;
    (update && target || close).focus({preventScroll:true});
    dialog.scrollTop = update ? scroll : 0;
  }
  function bind(node, key, label, items, item) {
    function select() {
      if (typeof item==="function") return item();
      selected = key;
      open(item);
    }
    if (key === selected && item.items) list = item;
    controls.set(key, node);
    tips.set(key, items);
    node.setAttribute("aria-label", label);
    node.setAttribute("data-tip", key);
    node.addEventListener("focus", () => {
      if (!keyboard || drawing) return;
      focused = key;
      latest = "focus";
      showTip();
    });
    node.addEventListener("blur", () => {
      if (drawing || focused !== key) return;
      focused = null;
      showTip();
    });
    node.addEventListener("click", () => select());
  }

  function icon(parent,state) {
    const svg = element(parent,"svg",null,{viewBox:"-12 -12 24 24","aria-hidden":true,class:"icon "+state});
    element(svg,"circle",null,{r:11});
    if (state === "you" || state === "now") element(svg,"text",state === "you" ? "！" : "●",{"font-size":13});
  }

  let zoom, savedPage, returnKey;
  const help=get("help"), legend=get("legend");
  function explain(on) {
    legend.hidden=!on;
    help.setAttribute("aria-expanded",on);
  }
  explain(false);
  help.addEventListener("click",()=>explain(legend.hidden));
  document.addEventListener("click",e=>{
    if (!legend.hidden && e.target!==help && !legend.contains(e.target)) explain(false);
  });
  function toggle(name) {
    returnKey="ring:"+name;
    if (zoom) { zoom=null; page=savedPage; }
    else { zoom=name; savedPage=page; page=0; }
    redraw();
  }
  chart.addEventListener("click",e=>{if (zoom && e.target===chart) toggle(zoom);});

  let cache;
  function draw(groups,count,focus) {
    if (chart.clientWidth===0 || chart.clientHeight===0) return;
    const w=Math.max(300,chart.clientWidth||get("map").clientWidth||800);
    const h=Math.max(520,chart.clientHeight||get("map").clientHeight||600);
    const group=groups.find(g=>g.name===zoom);
    if (zoom && !group) {zoom=null;page=savedPage;returnKey="refresh";}
    const signature=JSON.stringify([groups,w,h,zoom]);
    if (signature!==cache?.signature) cache={signature,pages:group?expanded(group,w,h):layout(groups,w,h)};
    const {pages}=cache;
    const key=returnKey || selected || focus;
    const found=pages.findIndex(p=>p.rings.some(g=>g.dots.some(d=>d.item.ref===key)));
    const hasRing=p=>p?.rings.some(g=>"ring:"+g.group.name===returnKey);
    const back=!zoom && returnKey?.startsWith("ring:") ?
      (hasRing(pages[savedPage])?savedPage:pages.findIndex(hasRing)):-1;
    page=found>=0?found:back>=0?back:Math.min(page,pages.length-1);
    const current=pages[page], {core,rings}=current;
    const paths=current.paths??=decorate(current,groups,w,h);
    const nav=get("pages");
    nav.replaceChildren();
    if (pages.length>1) {
      const change=(delta,label)=>{
        const b=element(nav,"button",label,{"aria-label":delta<0?"前のページ":"次のページ"});
        controls.set(label,b);
        b.addEventListener("click",()=>{
          page=(page+delta+pages.length)%pages.length;
          returnKey=label;
          redraw();
        });
      };
      change(-1,"‹");
      const other=pages.some((p,k)=>k!==page && p.rings.some(g=>g.dots.some(d=>d.item.state==="you")));
      element(nav,"span",(page+1)+"/"+pages.length+(other?" ！":""));
      change(1,"›");
    }
    chart.replaceChildren();
    const svg=element(chart,"svg",null,{"aria-hidden":true});
    const marker=element(element(svg,"defs"),"marker",null,{id:"arrow",markerUnits:"userSpaceOnUse",
      markerWidth:10,markerHeight:10,refX:10,refY:5,orient:"auto"});
    element(marker,"polygon",null,{points:"0,0 10,5 0,10",fill:"var(--ink)",stroke:"none"});
    for (const {d,orange,faded} of paths) {
      element(svg,"path",null,{d,opacity:faded ? .35 : 1,
        ...(orange?{stroke:"var(--amber)","stroke-width":5}:{"marker-end":"url(#arrow)"})});
    }
    function place(tag,p,cls,text) {
      const node=element(chart,tag,text,{class:cls});
      const width=p.width||2*p.r,height=p.width?26:2*p.r;
      Object.assign(node.style,{left:p.x-width/2+"px",top:p.y-height/2+"px",width:width+"px",height:height+"px"});
      return node;
    }
    const turns=groups.flatMap(g=>g.items.filter(i=>i.state==="you"));
    if (core) {
      const hot=count>0 && turns.length>0;
      const node=place(hot?"button":"div",core,"core"+(hot?" hot":"")+(core.r<80?" compact":""));
      element(node,"span","あなた待ち");
      element(node,"b",count??"—");
      if (hot) bind(node,"core","あなた待ち "+count+"件",turns.map(tip),
        turns.length===1?turns[0]:{name:"あなたの番",items:turns,asks:true});
    }
    for (const g of rings) {
      const {name,items}=g.group;
      const compact=g.r<67;
      const node=place("button",g,"ring"+(compact?" compact":""));
      element(node,"b",items.length);
      const title=ringTitle(name,g.r);
      for (const line of title.lines) element(node,"span",line).style.fontSize=title.font+"px";
      const label=name+" 残り "+items.length+"件";
      bind(node,"ring:"+name,label,[[label]],()=>toggle(name));
      for (const d of g.dots) {
        const i=d.item;
        const dot=place("button",d,"dot "+i.state);
        icon(dot,i.state);
        bind(dot,i.ref,describe(name,i),[tip(i)],i);
        if (d.label) {
          const label=place("span",d.label,i.state==="you"?"amber":"",d.label.text??i.name);
          label.style.fontSize=group?(w>=1100?"20px":"15px"):"18px";
          if (group) label.style.textAlign=d.label.sign>0?"left":"right";
        }
      }
    }
    legend.replaceChildren();
    const shown=new Set(rings.flatMap(g=>g.dots.map(d=>d.item.state)));
    for (const [key,label] of Object.entries(states)) if (shown.has(key)) {
      const row=element(legend,"div");
      icon(row,key);
      element(row,"span",label);
    }
    if (paths.some(p=>!p.orange)) element(legend,"div","→ 終わると進む");
    if (paths.some(p=>p.orange)) element(legend,"div","橙の線 返事を待っている",{class:"amber"});
  }
  function dayRow(day, groups,today) {
    const row = element(get("plan"),"div",null,{class:"day"});
    element(row,"b",day.date.slice(5).split("-").map(Number).join("/"),{class:day.date===today?"today":""});
    const works = groups.flatMap(g => g.items.filter(i =>
      i.start && i.start <= day.date && day.date <= i.end).map(i => [g.name,i]));
    const refs = new Map(works.map(w => [w[1].ref,w]));
    const entries = day.items.map((i,n) => i.ref ? refs.get(i.ref) : works[n])
      .filter(Boolean).sort((a,b) => (b[1].state === "you") - (a[1].state === "you"));
    if (!entries.length) return;
    const items = entries.map(([,i]) => tip(i));
    const list = {name:day.date+" の予定",items:entries.map(w => w[1])};
    const label = day.date+" "+entries.map(w => describe(...w)).join(" ／ ");
    row.setAttribute("aria-label",label);
    row.setAttribute("data-tip",day.date);
    controls.set(day.date,row);
    tips.set(day.date,items);
    const slots=Math.min(4,Math.max(1,Math.floor((row.clientWidth||160)/36)));
    const limit=entries.length>slots?slots-1:slots;
    for (const [group,i] of entries.slice(0,limit)) {
      const dot=element(row,"button");
      icon(dot,i.state);
      bind(dot,day.date+i.ref,describe(group,i),[tip(i)],i);
    }
    if (entries.length > limit) {
      const more = element(row,"button","＋"+(entries.length-limit));
      bind(more,day.date+"more",label,items,list);
    }
  }
  return function render(data, offline = false, now = Date.now()) {
    redraw = () => render(data,offline,now);
    drawing = true;
    const focus = [...controls].find(([, node]) => node === document.activeElement)?.[0];
    controls.clear();
    tips.clear();
    const message = notice(data, offline, now);
    get("notice").textContent = message;
    document.body.classList.toggle("stale", !!message && data?.waiting != null);
    get("stamp").textContent = stamp(data, now);
    get("problems").textContent = data?.problems ? "分け方に読めない行 " + data.problems + "件" : "";
    staleTime = message && data?.source?.last_success ? data.source.last_success.slice(-5)+" 時点" : "";
    timestamp = data?.source?.last_success;
    list = null;
    const groups = visible(data?.groups || []);
    const count = data?.waiting;
    const failed=offline || (data?.source?.status==="stale" && data.source.reason!=="STALE_AGE");
    draw(groups,count===0 && failed?null:count,focus);
    get("run").textContent=count!=null && data.codex_running>0?"● Codex "+data.codex_running:"";
    get("plan").replaceChildren();
    get("schedule").hidden=count==null;
    if (count!=null) for (const day of data.plan||[]) dayRow(day,groups,data.today);
    const empty=tabName==="plan" && !get("plan").children.length;
    get("empty").textContent = empty ? (count == null ? message : "なし") : "";
    if (dialog.open) {
      const item = opened.item.items ? list :
        groups.flatMap(g => g.items).find(i => i.ref === opened.item.ref);
      if (offline || count == null) {
        current.label = current.time ? current.time.slice(-5)+" 時点" : "";
        timeNode.textContent = current.label;
      } else if (item) {
        show(item,timestamp,staleTime,true);
      } else {
        const time = opened.time;
        show(opened.item,time,time ? time.slice(-5)+" 時点" : "",true);
      }
    } else (returnKey==="refresh"?get("refresh"):controls.get(returnKey||focus))?.focus({preventScroll:true});
    returnKey=null;
    drawing = false;
    if (!controls.has(focused)) focused = null;
    checkTip();
  };
}

if (typeof module !== "undefined") module.exports = {ringTitle, layout, expanded, decorate, visible, summary, dashboard, tipPlace};
else {
  const get = id => document.getElementById(id);
  const render = dashboard(get);
  const refresh = get("refresh");
  let last, offline, timer, held = false, waiting = false;
  // 押している最中に丸を入れ替えるとクリックが消えるので、離すまで描き直しを待つ。
  function update() {
    waiting = held;
    if (!held) render(last, offline);
  }
  function release() {
    setTimeout(() => {
      held = false;
      if (waiting) update();
    });
  }
  for (const type of ["pointerdown","keydown"]) document.addEventListener(type, e => {
    if (e.type === "pointerdown" || e.key === " ") held = true;
  }, true);
  for (const type of ["pointerup","pointercancel","keyup"]) document.addEventListener(type, release, true);
  window.addEventListener("blur", release);
  function feedback(message) {
    clearTimeout(timer);
    get("feedback").textContent = message;
    timer = setTimeout(() => get("feedback").textContent = "", 3000);
  }
  new ResizeObserver(() => {
    if (last || offline) update();
  }).observe(get("map"));
  async function read(manual) {
    if (refresh.getAttribute("aria-disabled") === "true") {
      if (manual) feedback("取得中");
      return;
    }
    refresh.setAttribute("aria-disabled", "true");
    try {
      const response = await fetch("/api/map" + (manual ? "?refresh=1" : ""),
        {signal: AbortSignal.timeout(manual ? 155000 : 25000)});
      if (!response.ok) throw new Error();
      const data = await response.json();
      if (data.waiting != null || last?.waiting == null) last = data;
      const result = data.refresh_result?.G;
      if (manual && result?.status === "skipped") feedback("あと " + result.retry_after_seconds + " 秒");
      if (manual && result?.status === "in_progress") feedback("取得中");
      offline = data !== last;
      update();
    } catch {
      offline = true;
      update();
    } finally {
      refresh.setAttribute("aria-disabled", "false");
    }
  }
  refresh.addEventListener("click", () => read(true));
  render({source:{reason:"NOT_FETCHED"}});
  read(false);
  setInterval(() => read(false), 30000);
}
