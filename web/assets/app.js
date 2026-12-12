"use strict";
// All strings originating in SQLite are text nodes. Commands are never executed.
const $ = id => document.getElementById(id);
const names = {overview:"Operations overview", fleet:"Fleet & surface", markets:"Market opportunities",
  intel:"Rival intelligence", queue:"Approval queue"};
const state = {page:"overview", data:null, paused:false, range:48, peers:[], operator:"karan",
  body:"", resource:"", selected:null, lastReport:0, active:null, offline:false};
const icons = {
  pause:"M8 5v14M16 5v14", play:"M7 5l12 7-12 7Z",
  refresh:"M20 5v6h-6 M4 19v-6h6 M5 8a8 8 0 0 1 14-1l1 4 M19 16a8 8 0 0 1-14 1l-1-4",
  lock:"M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3 M12 14v3",
  db:"M4 6a8 3 0 0 1 16 0a8 3 0 0 1-16 0v12a8 3 0 0 0 16 0V6 M4 12a8 3 0 0 0 16 0",
  copy:"M9 9h11v12H9z M15 5V3H4v12h2",
  bolt:"M14 2 4 14h7l-1 8 10-12h-7z",
  chip:"M5 5h14v14H5z M9 9h6v6H9z M9 2v3 M15 2v3 M9 19v3 M15 19v3 M2 9h3 M2 15h3 M19 9h3 M19 15h3",
  cube:"M3 7 12 2l9 5v10l-9 5-9-5z M3 7l9 5 9-5 M12 12v10",
  ore:"M3 9 7 4h10l4 5-9 11z M3 9h18 M9 9l3 11 3-11-3-5z",
  scan:"M3 8V3h5 M16 3h5v5 M21 16v5h-5 M8 21H3v-5 M7 12h10 M12 7v10",
  pulse:"M2 12h5l3-9 4 18 3-9h5",
  done:"M5 13l4 4L19 6",
};
function el(tag, cls="", text) {
  const n = document.createElement(tag);
  if (cls) n.className=cls;
  if (text!=null) n.textContent=text;
  return n;
}
function svg(tag, attrs, label) {
  const n=document.createElementNS("http://www.w3.org/2000/svg",tag);
  for (const [key,val] of Object.entries(attrs)) n.setAttribute(key,val);
  if (label!=null) n.textContent=label;
  return n;
}
function icon(key) {
  const n=svg("svg",{viewBox:"0 0 24 24",class:"icon",fill:"none",stroke:"currentColor",
    "stroke-linecap":"round","stroke-linejoin":"round","stroke-width":1.7,"aria-hidden":true});
  n.append(svg("path",{d:icons[key]}));
  return n;
}
function empty(title,description="",key="pulse") {
  const n=el("div","empty");
  n.append(icon(key),el("b","",title),el("span","",description));
  return n;
}
function tag(text,style=""){return el("span","tag "+style,text)}
const num=Number.isFinite;
const fmt=(v,d=0)=>num(v)?v.toLocaleString("en-US",{maximumFractionDigits:d}):"—";
const dollars=(v,d=0)=>num(v)?(v<0?"−$":"$")+fmt(Math.abs(v),d):"—";
const pct=(v,d=1)=>num(v)?fmt(v*100,d)+"%":"—";
const title=v=>v?String(v).replaceAll("_"," ").replace(/\b\w/g,m=>m.toUpperCase()):"—";
const tick=t=>num(t)?"T "+fmt(t):"";
const label=(value,unit,d=1)=>num(value)?fmt(value,d)+" "+unit:"—";
const secs=x=>num(x)?(x<60?Math.floor(x)+"s":Math.floor(x/60)+"m")+" ago":"unavailable";
const dot=color=>{const d=el("i","dot");d.style.color=color;return d};
function bar(value,color) {
  const b=el("div","bar"), n=el("span");
  n.style.width=Math.max(0,Math.min(100,100*value))+"%";
  n.style.color=color; b.append(n); return b;
}
function choices(select,entries,value,change) {
  if(select.options.length!==entries.length||entries.some(([id,name],i)=>
    select.options[i].value!==String(id)||select.options[i].text!==name))
    select.replaceChildren(...entries.map(([id,name])=>new Option(name,id)));
  select.value=value;
  select.onchange=()=>change(select.value);
}
function mark(group,active) {
  for(const b of document.querySelectorAll(group+" button"))
    b.setAttribute("aria-pressed",b.value===String(active));
}
const colors=["#ff914f","#859cff","#51c9bd"];
const available=()=>state.data?.board?.companies||[];
const activeCompany=()=>available().find(c=>c.id===state.data.company_id);
function chooseSeries(){
  const companies=available(), own=activeCompany();
  const chosen=own?[own]:[];
  if(own&&state.solo)return [{...own,color:colors[0],values:own.values.slice(-state.range)}];
  for(let i=0;i<2;i++){
    const options=companies.filter(c=>!chosen.includes(c));
    const pick=options.find(c=>c.id===state.peers[i])||options[0];
    if(pick){state.peers[i]=pick.id;chosen.push(pick)}
  }
  return chosen.map(c=>({...c,color:colors[c===own?0:state.peers.indexOf(c.id)+1],values:c.values.slice(-state.range)}));
}
function legend(){
  const mine=activeCompany(), children=[];
  for(const c of chooseSeries()){
    const n=el("div","legend-item");
    n.append(dot(c.color));
    if(mine?.id===c.id) n.append(el("span","",c.name+" · You"));
    else {
      const i=state.peers.indexOf(c.id), select=el("select");
      select.setAttribute("aria-label","Comparison company "+(i+1));
      choices(select,available().filter(x=>x!==mine&&x.id!==state.peers[1-i])
        .map(x=>[x.id,(x.rank?"#"+x.rank+"  ":"")+x.name]),c.id,
        id=>{state.peers[i]=id;legend();chart()});
      n.append(select);
    }
    children.push(n);
  }
  if(mine&&available().length>1){
    const zoom=el("button","focus",state.solo?"Compare rivals":"Solo");
    zoom.type="button"; zoom.title=state.solo?"Restore selected rivals":"Show our company only";
    zoom.onclick=()=>{state.solo=!state.solo;legend();chart()};
    children.push(zoom);
  }
  $("legend").replaceChildren(...children);
}

function chart() {
  if (!state.data || state.page!=="overview") return;
  const box=$("plot"), w=box.clientWidth,h=box.clientHeight;
  const ticks=(state.data.board?.ticks||[]).slice(-state.range);
  const series=chooseSeries(), all=series.flatMap(c=>c.values.filter(num));
  const own=activeCompany(), first=own?.values.slice(-state.range).find(num);
  const value=own?.nev, gain=num(first)&&num(value)&&ticks.length>1?value-first:null;
  $("nev").textContent=dollars(value);
  $("nev").title=dollars(value,2);
  $("delta").className=!gain?"dim":gain>0?"good":"bad";
  $("delta").textContent=num(gain)?(gain>0?"+":"")+dollars(gain):"";
  $("delta").title="Change since the first visible observation";
  $("rank").textContent=num(own?.rank)?"Rank "+own.rank+" of "+available().length:"";
  if(!all.length||!ticks.length||w<10){
    box.replaceChildren(empty("Waiting for the leaderboard","Each new cached sample will appear here."));
    return;
  }
  const l=w<480?57:70,r=w-10,top=15,bt=h-32,span=bt-top;
  const min=Math.min(...all),max=Math.max(...all);
  const pad=Math.max((max-min)*.09,Math.abs(max)*.005,1);
  const lo=min-pad,hi=max+pad;
  const x=i=>ticks.length===1?(r+l)/2:l+(r-l)*(ticks[i]-ticks[0])/(ticks.at(-1)-ticks[0]);
  const y=v=>bt-span*(v-lo)/(hi-lo);
  const root=svg("svg",{viewBox:[0,0,w,h].join(" "),tabindex:0,"aria-label":
    "Net economic value from tick "+ticks[0]+" to "+ticks.at(-1)+". Use arrow keys to inspect values."});
  const defs=svg("defs",{}),fade=svg("linearGradient",{id:"fade",x1:0,x2:0,y1:0,y2:1});
  fade.append(svg("stop",{offset:"0%","stop-color":colors[0],"stop-opacity":.17}),
    svg("stop",{offset:"100%","stop-color":colors[0],"stop-opacity":0}));
  defs.append(fade);root.append(defs);
  const axis=new Intl.NumberFormat("en-US",{notation:"compact",style:"currency",currency:"USD",maximumFractionDigits:2});
  for(let j=0;j<=4;j++){
    const v=lo+(hi-lo)*j/4,Y=y(v);
    root.append(svg("line",{x1:l,x2:r,y1:Y,y2:Y,stroke:"#26303d","stroke-dasharray":j?"3 4":"0"}),
      svg("text",{x:l-11,y:Y+4,"text-anchor":"end"},axis.format(v)));
  }
  const steps=Math.min(ticks.length-1,Math.max(1,Math.floor((r-l)/94)));
  let prev=-100;
  for(let j=0;j<=steps;j++){
    const i=steps?Math.round(j*(ticks.length-1)/steps):0;
    const pos=x(i),end=i===ticks.length-1;
    if(pos-prev<(prev===l?92:65)||(!end&&r-pos<88))continue;
    root.append(svg("text",{x:pos,y:h-8,"text-anchor":steps===0?"middle":j===0?"start":end?"end":"middle"},tick(ticks[i])));
    prev=pos;
  }
  for(const c of [...series].reverse()){
    let pts=[];
    const flush=()=>{
      if(!pts.length)return;
      const d="M"+pts.map(p=>p.join(",")).join(" L");
      if(c.color===colors[0]) root.append(svg("path",{d:d+" V"+bt+" H"+pts[0][0]+" Z",fill:"url(#fade)"}));
      root.append(svg("path",{d,fill:"none",stroke:c.color,"stroke-width":c.color===colors[0]?2.6:1.85,"stroke-linejoin":"round","stroke-linecap":"round"}));
      if(pts.length===1||pts.at(-1)[0]===x(ticks.length-1)){
        const [cx,cy]=pts.at(-1);
        root.append(svg("circle",{cx,cy,r:4,fill:c.color,stroke:"#121821","stroke-width":1.5}));
      }
      pts=[];
    };
    c.values.forEach((v,i)=>{if(num(v))pts.push([x(i),y(v)]);else flush()});flush();
  }
  const guide=svg("g",{}), tip=el("div","tooltip");
  tip.hidden=true;root.append(guide);
  let selected=ticks.length-1;
  function point(i){
    selected=Math.max(0,Math.min(ticks.length-1,i));
    const cx=x(selected);
    guide.replaceChildren(svg("line",{x1:cx,x2:cx,y1:top,y2:bt,stroke:"#78869d","stroke-dasharray":"4 4"}));
    tip.replaceChildren(el("span","stamp",tick(ticks[selected])));
    for(const c of series){
      const v=c.values[selected];
      if(num(v))guide.append(svg("circle",{cx,cy:y(v),r:3.5,fill:c.color}));
      const row=el("div","row");
      row.append(dot(c.color),el("span","",c.name),el("span","mono",dollars(v,2)));
      tip.append(row);
    }
    tip.hidden=false;
    tip.style.top="9px";
    tip.style.left=Math.max(0,Math.min(w-tip.offsetWidth,cx>w/2?cx-tip.offsetWidth-12:cx+12))+"px";
  }
  const clear=()=>{guide.replaceChildren();tip.hidden=true};
  root.onpointermove=e=>{
    const px=e.clientX-root.getBoundingClientRect().left;
    point(ticks.reduce((best,_,i)=>Math.abs(x(i)-px)<Math.abs(x(best)-px)?i:best,0));
  };
  root.onkeydown=e=>{
    if(e.key==="Escape")clear();
    if(e.key==="ArrowLeft"||e.key==="ArrowRight"){e.preventDefault();point(selected+(e.key==="ArrowLeft"?-1:1))}
  };
  root.onpointerleave=clear;root.onblur=clear;root.onfocus=()=>point(selected);
  box.replaceChildren(root,tip);
}
function demand(data){
  const defs={
    orbital_compute:["Orbital compute","chip","#9b9eff"],
    beamed_energy:["Beamed energy","bolt","#f3b363"],
    zero_g_manufacturing:["Zero-G manufacturing","cube","#54c9be"],
    rare_metals:["Rare metals","ore","#6fb6ff"]
  };
  $("macro-tick").textContent=tick(data?.tick);
  const curves=[];
  for (const s of data?.sectors||[]){
    const [name,symbol,color]=defs[s.id]||[title(s.id),"cube","#97adc5"];
    const n=el("div","curve"),head=el("div","curve-title"),bottom=el("div","row");
    const mark=icon(symbol);mark.style.color=color;
    head.append(mark,el("span","",name),el("strong",s.ratio>=1?"warn":"",pct(s.ratio)));
    const price=dollars(s.price,2);
    bottom.append(el("span","",fmt(s.supply,2)+" / "+fmt(s.capacity,2)+" "+s.unit),
      el("span","",price+" / "+s.unit));
    n.append(head,bar(s.ratio||0,color),bottom);curves.push(n);
  }
  $("curves").replaceChildren(...(curves.length?curves:[empty("No macro data","Waiting for cached demand curves.")]));
}

function table(headers,rows){
  const wrap=el("div","scroll"), t=el("table"), head=el("thead"),body=el("tbody"),h=el("tr");
  for(const v of headers){const col=el("th","",v);col.scope="col";h.append(col)}
  head.append(h);
  for(const values of rows){
    const tr=el("tr");
    values.forEach((v,i)=>{
      const cell=el("td");
      if(i>0&&i<headers.length-1)cell.dataset.key=headers[i];
      if (v instanceof Node)cell.append(v);else cell.textContent=v??"—";
      if (typeof v==="string"&&v.startsWith("$"))cell.className="amount";
      tr.append(cell);
    });
    body.append(tr);
  }
  t.append(head,body);wrap.append(t);return wrap;
}
function stack(value,sub,cls=""){
  const group=el("div",cls);
  if(value instanceof Node)group.append(value);else group.textContent=value;
  if(sub)group.append(el("small","",sub));
  return group;
}
function fleet(data){
  const list=data.fleet||[], count=list.filter(x=>x.has_fault).length;
  const wrecks=list.filter(x=>num(x.health)&&x.health<=.05).length;
  const damaged=list.filter(x=>num(x.health)&&x.health>.05&&x.health<.5).length;
  $("fleet-count").textContent=data.fleet?fmt(list.length):"—";
  $("fleet-status").replaceChildren(tag(count?count+(count===1?" fault":" faults"):
    list.length?"No reported faults":"Waiting",count?"bad":list.length?"good":""));
  if(damaged) $("fleet-status").append(tag(damaged+" below 50%","warn"));
  if(wrecks) $("fleet-status").append(tag(wrecks+" wrecked","bad"));
  if(!list.length){
    $("vehicles").replaceChildren(empty("No fleet telemetry","Waiting for the next assembly report."));return;
  }
  const rows=list.map(a=>{
    const age=data.pulse?.tick-a.tick;
    const name=stack(el("b","",a.label||a.assembly_id),title(a.node_id)+(a.in_transit?" · In transit":""));
    name.title=a.assembly_id+" · "+tick(a.tick)+" · "+label(a.fuel_t,"t fuel");
    const health=el("div","",pct(a.health,0));
    if(num(a.health))health.append(bar(a.health,a.has_fault||a.health<=.05?"var(--red)":a.health<.5?"var(--gold)":"var(--green)"));
    const temp=stack(label(a.bus_temp_k,"K"),a.thermal==="nominal"?"Nominal":title(a.thermal),
      ["freeze","thermal_runaway"].includes(a.thermal)?"bad":a.thermal==="nominal"?"":"warn");
    const power=stack(pct(a.power_ratio,0),label(a.battery_kwh,"kWh"));
    const live=a.link_tier==="high_gain_pass";
    const wreck=num(a.health)&&a.health<=.05;
    const status=wreck?"Wreck":a.has_fault?"Fault":live?"High gain":a.link_tier==="low_rate_beacon"?"Beacon":
      a.link_tier==="occluded_blackout"?"Blackout":title(a.link_tier);
    const pass=num(a.next_pass_tick)&&a.next_pass_tick>data.pulse?.tick?"Next "+tick(a.next_pass_tick):tick(a.tick);
    const link=stack(tag(status,a.has_fault||wreck?"bad":live?"good":"warn"),
      (age>1?"Seen "+tick(a.tick)+" · ":"")+(a.has_fault?title(a.link_tier)+" · ":"")+pass);
    return [name,health,temp,power,link];
  });
  $("vehicles").replaceChildren(table(["Assembly","Health","Bus temp.","Power","Link / pass"],rows));
}
let snackTimer;
function toast(text) {
  $("snack").textContent=text;$("snack").hidden=false;
  clearTimeout(snackTimer);snackTimer=setTimeout(()=>$("snack").hidden=true,3200);
}
function requests(){
  const data=state.data, list=data.approvals;
  const pending=list?.length||0;
  $("badge").textContent=pending||"";
  $("count").replaceChildren(tag(list?pending+" pending":"Unavailable",pending?"warn":""));
  mark(".operators .range",state.operator);
  document.querySelector(".operators").hidden=!pending;
  if(!pending){
    $("requests").replaceChildren(empty(list?"No pending requests":"Queue unavailable",
      list?"New requests will appear here.":"No approval log was found.",list?"done":"lock"));return;
  }
  const rows=list.map(a=>{
    const n=el("article","request"),row=el("div","row"),resync=a.scopes.includes("resync");
    row.append(el("b","",a.intent||a.summary||"Pending request"),
      el("strong",resync?"warn":"",resync?"Metered":dollars(a.estimated_usd,2)));
    n.append(row,el("p","",a.id+" · "+a.scopes.map(title).join(", ")));
    if(a.summary&&a.intent!==a.summary)n.append(el("p","",a.summary));
    if(resync)n.append(el("p","","The cash estimate excludes potential DSN charges. Verify usage first."));
    const cmd=a.commands[state.operator];
    if(!cmd){
      n.append(el("p","",data.status==="demo"?"Demo only · Copy disabled":"Unavailable for this request ID"));
      return n;
    }
    const line=el("div","command"), code=el("code","",cmd),copy=el("button","copy");
    copy.title="Copy command";copy.setAttribute("aria-label","Copy command for "+a.id);
    copy.append(icon("copy"));
    copy.onclick=async()=>{
      try {
        const latest=await get("/api/snapshot");
        if(!latest.approvals?.some(item=>item.id===a.id&&item.commands[state.operator]===cmd)){
          toast("Request has changed. Review the refreshed queue.");refresh(true);return;
        }
        try {await navigator.clipboard.writeText(cmd);toast("Command copied for "+title(state.operator))}
        catch{
          const selection=window.getSelection();selection.removeAllRanges();
          const range=document.createRange();range.selectNodeContents(code);selection.addRange(range);
          toast("Use your keyboard to copy the selected command.");
        }
      }catch{toast("Cannot verify this request. Check the local log.")}
    };
    line.append(code,copy);n.append(line);return n;
  });
  $("requests").replaceChildren(...rows);
}
function scans(){
  const data=state.data.scans, all=data?.cells||[], target=$("geoscan");
  $("body").parentElement.hidden=!all.length;
  if(!all.length){
    target.replaceChildren(empty("No scans received","The first geoscan will populate this map.","scan"));return;
  }
  const opts=values=>[...new Set(values)].sort().map(b=>[b,title(b)]);
  const bodies=opts(all.map(x=>x.body_id));
  if(!bodies.some(([id])=>id===state.body))state.body=bodies.find(([id])=>id==="moon")?.[0]||bodies[0][0];
  choices($("body"),bodies,state.body,id=>{state.body=id;state.selected=null;scans()});
  const cells=all.filter(c=>c.body_id===state.body&&num(c.lat_deg)&&num(c.lon_deg));
  const minerals=opts(cells.flatMap(c=>Object.keys(c.grades)));
  if(!minerals.some(([id])=>id===state.resource))state.resource=minerals.find(([id])=>id==="water_ice")?.[0]||minerals[0]?.[0];
  choices($("resource"),minerals,state.resource,id=>{state.resource=id;state.selected=null;scans()});
  const valid=cells.filter(c=>num(c.grades[state.resource]));
  if(!valid.length){target.replaceChildren(empty("No usable grade readings"));return}
  const grade=c=>c.grades[state.resource],values=valid.map(grade);
  const lo=Math.min(...values),hi=Math.max(...values);
  const palette=[[29,50,69],[36,125,132],[102,196,167],[247,216,132],[255,135,64]];
  function shade(v){
    const f=hi===lo?2:4*(v-lo)/(hi-lo),k=Math.min(3,Math.floor(f));
    return "rgb("+palette[k].map((s,i)=>Math.round(s+(f-k)*(palette[k+1][i]-s))).join(",")+")";
  }
  const w=Math.max(230,target.clientWidth),h=w<520?190:235;
  const map=svg("svg",{viewBox:[0,0,w,h].join(" "),role:"group","aria-label":title(state.resource)+" grade by location"});
  function axis(v,length){
    const distinct=[...new Set(v)].sort((a,b)=>a-b);
    const min=distinct[0],max=distinct.at(-1);
    const step=distinct.length===1?1:Math.min(...distinct.slice(1).map((n,i)=>n-distinct[i]));
    const size=length*step/(max-min+step);
    return {min,max,size,at:n=>size/2+(n-min)*(length-size)/(max-min||1)};
  }
  const X=axis(valid.map(c=>c.lon_deg),w-75),Y=axis(valid.map(c=>c.lat_deg),h-27);
  const info=el("div","scan-info");
  function inspect(c){
    state.selected=[c.lat_deg,c.lon_deg];
    info.replaceChildren(el("b","",pct(grade(c),4)+" "+title(state.resource)),
      el("span","",fmt(c.lat_deg,5)+"°, "+fmt(c.lon_deg,5)+"°"),
      el("span","","Slope "+label(c.terrain_slope_deg,"°")),
      el("span","","Boulders "+pct(c.boulder_hazard)),el("span","stamp",tick(c.scanned_tick)));
  }
  const rects=[];
  let idx=valid.findIndex(c=>c.lat_deg===state.selected?.[0]&&c.lon_deg===state.selected?.[1]);
  if(idx<0)idx=values.indexOf(hi);
  valid.forEach((c,i)=>{
    const cw=Math.max(2,X.size-2),ch=Math.max(2,Y.size-2);
    const rect=svg("rect",{x:55+X.at(c.lon_deg)-cw/2,y:h-27-Y.at(c.lat_deg)-ch/2,
      width:cw,height:ch,rx:Math.min(3,cw/5,ch/5),fill:shade(grade(c)),tabindex:i===idx?0:-1,
      "aria-label":c.lat_deg+"°, "+c.lon_deg+"°, "+pct(grade(c),5)});
    rect.onfocus=rect.onpointerenter=rect.onclick=()=>inspect(c);
    rect.onkeydown=e=>{
      if(!["ArrowLeft","ArrowRight","ArrowDown","ArrowUp"].includes(e.key))return;
      e.preventDefault();
      const next=rects[i+(["ArrowLeft","ArrowUp"].includes(e.key)?-1:1)];
      if(next){rect.setAttribute("tabindex",-1);next.setAttribute("tabindex",0);next.focus()}
    };
    rects.push(rect);map.append(rect);
  });
  for(const v of new Set([Y.min,Y.max]))map.append(svg("text",{x:47,y:h-23-Y.at(v),"text-anchor":"end"},fmt(v,3)+"°"));
  for(const v of new Set([X.min,X.max]))map.append(svg("text",{x:55+X.at(v),y:h-6,"text-anchor":"middle"},fmt(v,3)+"°"));
  const row=el("div","row"),scale=el("div","row");
  scale.append(el("span","stamp",pct(lo,3)),el("span","scale"),el("span","stamp",pct(hi,3)));
  row.append(el("span","stamp",fmt(valid.length)+" cells"+(data.truncated?" · recent subset":"")),scale);
  inspect(valid[idx]);target.replaceChildren(map,info,row);
}

function rates(data){
  const income=data.income, box=$("runrate");
  box.hidden=!income;
  if(!income)return;
  const stats=[["Solar",income.solar],["Compute",income.compute],["Cash change",income.cash],
    ["Debt change",income.debt],["Cash less debt · change",income.cash_less_debt]];
  box.replaceChildren(stack("Per tick",fmt(income.ticks)+" ticks","rate-title"),
    ...stats.map(([name,value],idx)=>{
      const item=el("div"),delta=idx>1&&num(value)&&value>0?"+":"";
      item.append(el("span","",name),el("b",idx===4&&num(value)?value>0?"good":value<0?"bad":"":"",
        delta+dollars(value,2)));return item;
    }));
  box.title="Average per tick from "+tick(income.start)+" to "+tick(income.end)+". Cash and debt changes include principal movements.";
}
function settled(){
  const panel=$("settled"),sales=state.data?.sales||{},list=sales.completed||[];
  panel.hidden=!list.length;
  if(!list.length)return;
  const head=el("div","panel-title");
  head.append(el("h2","","Settled sales"),tag(fmt(list.length)+" paid","good"));
  const line=el("div","row sales-total");
  line.append(el("b","",dollars(sales.total_usd,2)),el("small","stamp",fmt(sales.ads.length)+" listings"));
  const rows=list.slice(0,5).map(deal=>{
    const n=el("div","row sale");
    n.append(stack(deal.asset||title(deal.kind),deal.id+" · "+deal.buyer),el("b","good","+"+dollars(deal.payment,2)));
    n.title=title(deal.kind)+(num(deal.settled_tick)?" · "+tick(deal.settled_tick):"");return n;
  });
  panel.replaceChildren(head,line,...rows);
}
function buyers(){
  const incoming=state.data?.sales?.proposals||[];
  const now=state.data?.pulse?.tick;
  $("proposals").replaceChildren(...incoming.map(p=>{
    const n=el("div","buyer"),head=el("div","row");
    const due=num(now)&&num(p.deadline_tick)?fmt(p.deadline_tick-now)+" ticks left":"Check expiry";
    head.append(tag("Incoming offer","warn"),el("b","",dollars(p.payment,2)));
    n.append(head,el("strong","",title(p.kind)+" · "+(p.asset||p.id)),
      el("small","",p.buyer+" · "+p.id),el("small","",due+" · "+tick(p.deadline_tick)));
    return n;
  }));
}
function section(heading,headers,rows,none,wide=false,note=""){
  const panel=el("section",wide?"panel wide":"panel"),t=el("div","panel-title");
  t.append(el("h2","",heading),tag(fmt(rows.length)));
  panel.append(t);
  if(note)panel.append(el("p","",note));
  panel.append(rows.length?table(headers,rows):empty(none));
  return panel;
}
function markets(d) {
  const sales=state.data.sales||{}, active=(d.books||[]).filter(b=>num(b.bid));
  const ad=(sales.ads||[]).map(r=>[stack(title(r.service_kind),r.id),title(r.node_id),
    r.description,dollars(r.unit_price,2)]);
  const panels=[
    section("Settled receipts",["Contract","Buyer","Asset","Settled","Received"],(sales.completed||[]).map(p=>[
      stack(title(p.kind),p.id),p.buyer,p.asset,tick(p.settled_tick),dollars(p.payment,2)]),
      "No settled receipts recorded",true,"Completed P2P sales only. Market purchases and solar earnings are separate."),
    section("Our resting orders",["Order","Commodity","Hub","Remaining","Limit / t","Expires"],
      (sales.open_orders||[]).map(o=>[stack(title(o.side),o.id),title(o.commodity),title(o.node_id),
        label(o.remaining_qty,"t",3),dollars(o.limit_price,2),tick(o.expires_tick)]),
      num(sales.book_tick)?"No open orders in this snapshot":"Waiting for the order book",true,
      tick(sales.book_tick)+" · An order earns nothing until a buyer and seller match."),
    section("Recent market fills",["Trade","Tick","Commodity","Quantity","Price / t","Gross"],
      (sales.fills||[]).map(f=>[stack(title(f.side),f.id),tick(f.tick),stack(title(f.commodity),title(f.node_id)),
        label(f.quantity,"t",3),dollars(f.price,2),el("b",f.side==="sell"?"good":"",
          (f.side==="sell"?"+":"−")+dollars(f.gross_usd,2))]),
      "No market fills recorded",true,"Latest 20 trades before fees. Purchases have a minus sign."),
    section("Buyers on the book",["Commodity","Hub","Bid / t","Bid depth"],active.map(b=>[
      title(b.commodity),title(b.node_id),dollars(b.bid,2),label(b.bid_depth_t,"t",3)]),
      "No bids in this snapshot",false,"Check inventory and buyer depth before quoting."),
    section("Incoming offers",["Contract","Buyer","Payment","Deadline"],(sales.proposals||[]).map(p=>[
      stack(p.asset||title(p.kind),p.id),p.buyer,dollars(p.payment,2),tick(p.deadline_tick)]),
      "No pending incoming offers",false,"Amounts are proposed. Only completed contracts settle."),
    section("Our service listings",["Service","Location","Public description","Unit price"],ad,
      "No published services in cache",true,tick(sales.listing_tick)),
    section("Order book",["Hub","Commodity","Bid / t","Bid depth","Ask / t","Ask depth"],
      (d.books||[]).map(b=>[title(b.node_id),title(b.commodity),dollars(b.bid,2),label(b.bid_depth_t,"t",3),
        dollars(b.ask,2),label(b.ask_depth_t,"t",3)]),"No orders in cache",true,
        tick(d.orderbook_tick)+" · "+fmt(d.earth_spaceports)+" Earth spaceports · "+fmt(d.rail_pairs_scanned)+" routes checked"),
    section("Orbital depots",["Location","Commodity","Price / t","Basis"],
      (d.depot_prices||[]).map(p=>[title(p.node_id),title(p.commodity),dollars(p.reference_usd_per_t,2),title(p.basis)]),
      "No depot references","", "Catalog midpoints are indicative."),
    section("Sourcing savings",["Destination","Origin","Delivered","Saving"],
      (d.rail_savings||[]).map(r=>[stack(title(r.to_spaceport),title(r.commodity)),title(r.from_spaceport),
        dollars(r.landed_usd,2),dollars(r.savings_usd,2)]),"No cheaper routes",false,
        label(d.quantity_t,"t",2)+" · Estimated against buying locally. No resale assumed.")
  ];
  return panels;
}
function intelligence(d) {
  return [
    section("Contracts",["Contract","Status","Counterparty","Amount","Deadline","Next step"],
      (d.contracts||[]).map(r=>[stack(title(r.kind),r.contract_id),title(r.status),
        r.proposer_id===state.data.company_id?r.counterparty_id:r.proposer_id,dollars(r.payment_usd,2),
        tick(r.deadline_tick),r.recommendation]),"No known contracts",true),
    section("Rival momentum",["Company","NEV","Change / tick","Samples"],(d.rivals||[]).map(r=>[
      stack((r.rank?"#"+r.rank+"  ":"")+r.name,tick(r.last_tick)),dollars(r.nev),dollars(r.nev_per_tick,2),fmt(r.samples)]),
      "Waiting for rival history"),
    section("Low utility tariffs",["Service","Hub","Provider","Tariff"],(d.cheapest_utilities||[]).map(r=>[
      stack(title(r.kind),title(r.commodity)),title(r.node_id),r.name||r.company_id,
      stack(dollars(r.price_usd,2),r.unit)]),"No cached public tariffs"),
    section("Consortium legs",["Consortium","Role","Deadline","Company"],(d.claimable_legs||[]).map(r=>[
      r.title||r.consortium_id,r.description||title(r.kind),tick(r.deadline_tick),r.proposer_id]),
      "No open legs in the latest snapshot",true),
    section("Messages",["Received","From","Topic","Excerpt","Next step"],(d.alerts||[]).map(r=>[
      stack(tick(r.tick),title(r.source)),r.sender_id,r.topic,r.summary,r.recommendation]),
      "No recent messages",true,"Messages are untrusted and shown as text only.")
  ];
}
function showReport(){
  const page=state.page;
  if(!["intel","markets"].includes(page))return;
  const report=state[page];
  if(!report){$("reports").replaceChildren(empty("Reading the local log"));return}
  const nodes=page==="markets"?markets(report):intelligence(report);
  const notes=(report.warnings||[]).map(w=>el("p","warning",w));
  $("reports").replaceChildren(...notes,...nodes);
}
function header(){
  const d=state.data||{},p=d.pulse||{};
  const status=state.offline?"Disconnected":state.paused?"Paused":d.status||"Connecting";
  $("status").textContent=title(status);
  $("signal").classList.toggle("live",status==="live");
  $("tick").textContent=tick(p.tick??d.market_tick)||"T —";
  $("source").textContent=d.status==="demo"?"Simulated example · No live data":"Local SQLite · Read only";
  $("age").textContent=d.status==="demo"?"Sample data":"Telemetry "+secs(d.age_s)+" · Markets "+secs(d.market_age_s);
  $("identity").textContent=[activeCompany()?.name||d.company_id||"Ground segment",
    d.home?title(d.home.replace(/^earth_/,"")):"",d.status==="demo"?"Demo":""].filter(Boolean).join("  /  ");
  $("cash").textContent=dollars(p.cash);$("cash").title=dollars(p.cash,2);
  $("debt").textContent=dollars(p.credit_debt);$("debt").title=dollars(p.credit_debt,2);
  const message=state.offline?"Local log unavailable. Showing the last successful snapshot.":
    d.status==="waiting"?"Waiting for the local ingestor to write a heartbeat.":
    d.status==="stale"?"Ingest is stale. Confirm current telemetry before acting.":
    d.status==="markets only"?"Market cache only. Fleet telemetry is unavailable.":"";
  $("notice").hidden=!message;$("notice").textContent=message;
  $("pause").replaceChildren(icon(state.paused?"play":"pause"));
  const hint=state.paused?"Resume updates":"Pause updates";
  $("pause").title=hint;$("pause").setAttribute("aria-label",hint);
}
function render(){
  header();
  if(!state.data)return;
  const offsets=[...document.querySelectorAll(".scroll")].map(n=>[n.scrollLeft,n.scrollTop]);
  const d=state.data;
  mark("#value .range",state.range);
  rates(d);settled();buyers();requests();fleet(d);
  if(state.page==="overview"){legend();chart();demand(d.macro)}
  if(["overview","fleet"].includes(state.page))scans();
  showReport();
  document.querySelectorAll(".scroll").forEach((n,i)=>{
    if(offsets[i])n.scrollTo(...offsets[i]);
  });
}
async function get(path){
  const res=await fetch(path,{cache:"no-store",signal:AbortSignal.timeout(9000)});
  if(!res.ok)throw new Error("unavailable");
  return res.json();
}
let requestId=0,interactingUntil=0;
for(const event of ["pointerdown","keydown","focusin","change"])
  document.addEventListener(event,e=>{
    if(e.target.closest?.("select, .copy, code, .plot svg, #geoscan rect"))
      interactingUntil=Date.now()+6000;
  });
async function refresh(force=false){
  if(!force&&(state.paused||document.hidden||state.active||Date.now()<interactingUntil))return;
  const id=++requestId,page=state.page;
  state.active=id;
  $("refresh").classList.add("busy");
  try{
    const d=await get("/api/snapshot");
    if(id!==requestId)return;
    state.offline=false;state.data=d;
    if(["markets","intel"].includes(page)&&(force||!state[page]||Date.now()-state.lastReport>9500)){
      const report=await get("/api/"+page);
      if(id!==requestId)return;
      state[page]=report;state.lastReport=Date.now();
    }
    render();
  }catch(e){
    if(id===requestId){state.offline=true;header()}
  }finally{
    if(id===requestId){state.active=null;$("refresh").classList.remove("busy")}
  }
}
function route(){
  const key=location.hash.slice(1);
  state.page=Object.hasOwn(names,key)?key:"overview";
  const page=state.page,overview=page==="overview",report=["markets","intel"].includes(page);
  $("title").textContent=names[page];
  for(const a of document.querySelectorAll("nav a")){
    if(a.hash==="#"+page)a.setAttribute("aria-current","page");else a.removeAttribute("aria-current");
  }
  $("reports").hidden=!report;$("overview").hidden=report;
  $("fleet-area").hidden=!overview&&page!=="fleet";
  $("commercial").hidden=!overview&&page!=="queue";
  $("commercial").classList.toggle("solo",!overview);
  $("fleet-area").classList.toggle("solo",!overview);
  $("value").hidden=$("demand").hidden=!overview;
  window.scrollTo(0,0);render();
  if(!state.paused)refresh(true);
}
for(const n of document.querySelectorAll("[data-icon]"))n.append(icon(n.dataset.icon));
for(const b of document.querySelectorAll("#value .range button"))b.onclick=()=>{state.range=Number(b.value);mark("#value .range",state.range);chart()};
for(const b of document.querySelectorAll(".operators button"))b.onclick=()=>{state.operator=b.value;requests()};
$("pause").onclick=()=>{
  state.paused=!state.paused;
  if(state.paused){requestId++;state.active=null;$("refresh").classList.remove("busy")}else refresh(true);
  header();
};
$("refresh").onclick=()=>refresh(true);
window.addEventListener("hashchange",route);
for(const a of document.querySelectorAll("nav a,.brand"))a.onclick=e=>{
  e.preventDefault();history.pushState(null,"",a.hash);route();
};
window.addEventListener("popstate",route);
let resizeFrame;
window.addEventListener("resize",()=>{
  cancelAnimationFrame(resizeFrame);resizeFrame=requestAnimationFrame(()=>{
    if(!state.data)return;
    chart();if(["overview","fleet"].includes(state.page))scans();
  });
});
window.addEventListener("visibilitychange",()=>{if(!document.hidden)refresh()});
route(); setInterval(refresh,3500);
