"use strict";
// The page carries summaries only. Positions, image pairs and MPC files are
// requested from the URL that served it.
const el = id => document.getElementById(id);
const DAY = 86400;
const iso = jd => new Date(Math.round((jd-2440587.5)*DAY*1000)).toISOString();
const range = (first,last) => first===last ? first : first+" to "+last;
const stamp = utc => typeof utc==="string" ? utc.replace("T"," ").replace(/Z$/,"") : "";
const plural = (n,word) => n+" "+word+(n===1?"":"s");
const either = list => list.length<2 ? list.join("") : list.slice(0,-1).join(", ")+" or "+list.at(-1);
const anchor = cospar => "sc-"+String(cospar).replace(/[^A-Za-z0-9_-]/g,"_");
const query = params => "?"+new URLSearchParams(params);
// Coverage stops just before its end time. Name the last day inside it.
const coverage = o => Number.isFinite(o.start)&&Number.isFinite(o.end)&&o.start<o.end
  ? range(iso(o.start).slice(0,10),iso(o.end-1/DAY).slice(0,10)) : "";
function make(tag,cls,...children) {
  const node=document.createElement(tag);
  if(cls)node.className=cls;
  node.append(...children);
  return node;
}
function action(label,run) {
  const button=make("button","link",label);
  button.type="button";button.onclick=run;
  return button;
}
function reference(label,url) {
  const a=make("a","",label||"Source");
  if(/^https?:\/\//.test(url))a.href=url;
  return a;
}
function file(id,name,text) {
  const a=el(id);
  if(a.href.startsWith("blob:"))URL.revokeObjectURL(a.href);
  a.href=URL.createObjectURL(new Blob([text],{type:name.endsWith(".json")?"application/json":"text/plain"}));
  a.download=name;
}
function copy(id,getText,fallback) {
  const button=el(id), original=button.textContent;
  button.onclick=async()=>{
    try {await navigator.clipboard.writeText(getText());button.textContent="Copied";}
    catch {
      const content=document.createRange();content.selectNodeContents(el(fallback));
      const selection=getSelection();selection.removeAllRanges();selection.addRange(content);
      button.textContent="Text selected";
    }
    setTimeout(()=>{button.textContent=original;},1800);
  };
}

// ---- Requests ----------------------------------------------------------------
// A message written for the reader. Any other error gets a general explanation.
class Notice extends Error {}
const STALE=new Notice("The orbit release has changed since you opened this page.");
const BAD_SITE="Unknown or mobile site. Try "+either(db.sites)+". Code 247 is for roving observers and needs a location.";
// Each panel has one active request. A new request, an edit or a closed dialog
// aborts it, so a late reply never replaces newer content.
function lane() {
  let active=new AbortController();
  return {
    cancel() {active.abort();},
    start() {active.abort();active=new AbortController();return active.signal;}
  };
}
const lanes={positions:lane(),pairs:lane(),records:lane()};
// Pairs and files name the release of this page, so releases are never mixed.
async function pinned(params,signal) {
  const response=await fetch(query({...params,release:db.release}),{signal});
  if(response.status===409||response.status===410)throw STALE;
  if(!response.ok)throw Error("HTTP "+response.status);
  return response;
}
// Report a failed request where its result would appear.
function explain(node,error,what,again) {
  const reload=label=>action(label,()=>location.reload());
  if(error===STALE)node.replaceChildren(STALE.message+" ",reload("Reload the page"));
  else node.replaceChildren(what+" could not be loaded. ",action("Try again",again)," or ",reload("reload the page"),".");
}

// ---- Predictions -------------------------------------------------------------
function parseTime(value) {
  const s=value.trim();
  if(/^\d{7}(\.\d{1,12})?$/.test(s))return Number(s);
  const normalized=s.replace(" ","T").replace(/Z$/,"");
  if(/^\d{4}-\d\d-\d\dT\d\d:\d\d(:\d\d(\.\d{1,3})?)?$/.test(normalized)) {
    const time=Date.parse(normalized+"Z");
    if(Number.isFinite(time)&&new Date(time).toISOString().startsWith(normalized))
      return time/86400000+2440587.5;
  }
  throw new Notice("Enter a UTC time like 2026-12-28 01:50:14.784 or a Julian date like 2461402.57656.");
}
function unavailable(o) {
  if(o.status==="pending")return "Calculating position";
  if(o.status==="suspended")return "Predictions are suspended until a new orbit solution is validated.";
  const dates=coverage(o);
  if(o.status==="outside_validity")return "Outside coverage."+(dates?" Available "+dates+" UTC.":"");
  return "No prediction is available.";
}
// Fill the table. Returns the plain text lines of the targets with a position.
function showRows(targets) {
  let text="";
  el("caution").hidden=!targets.some(o=>o.recovery);
  el("positionsbody").replaceChildren(...targets.map(o=>{
    const tr=make("tr","");
    tr.setAttribute("role","row");
    const cell=(cls,...content)=>{
      const c=make("td",cls,...content);
      c.setAttribute("role","cell");tr.append(c);
      return c;
    };
    const name=make("a","name",o.name);
    name.href="#"+anchor(o.cospar);
    cell("sc",name,make("small","",o.cospar));
    if(o.status!=="warning_only") {
      cell("out",unavailable(o)).colSpan=4;
      return tr;
    }
    cell("ra",o.ra);cell("dec",o.dec);
    cell("motion num",o.speed_as_min.toFixed(2));
    const latest=cell("latest num",make("time","",stamp(o.latest).slice(0,16)));
    if(o.recovery)latest.append(make("small","","Long-range forecast"));
    text+=o.ra+" "+o.dec+" "+o.name+"\n";
    return tr;
  }));
  return text;
}
function invalidate() {
  lanes.positions.cancel();
  el("results").hidden=el("api-results").hidden=true;
  el("error").textContent="";
  el("api-note").textContent="Run a valid prediction to generate an example query.";
}
async function predict() {
  invalidate();
  const signal=lanes.positions.start(), results=el("results");
  try {
    const site=el("site").value.trim().toUpperCase(), jd=parseTime(el("when").value);
    if(!/^[A-Z0-9]{3}$/.test(site)||site==="247")throw new Notice(BAD_SITE);
    // The rows keep their place while the server calculates.
    el("epoch").textContent=site+"  /  "+stamp(iso(jd))+" UTC";
    el("jd").textContent="JD "+jd.toFixed(8)+"  /  release "+db.release;
    showRows(db.objects.map(o=>({...o,status:"pending"})));
    results.setAttribute("aria-busy","true");results.hidden=false;
    const path=query({site,jd:jd.toFixed(10)});
    const response=await fetch(path,{cache:"no-store",signal});
    if(response.status===400)throw new Notice(BAD_SITE);
    if(!response.ok)throw Error("HTTP "+response.status);
    const result=await response.json();
    if(signal.aborted)return;
    if(result.release!==db.release)throw STALE;
    const text=showRows(result.epochs[0].targets);
    results.setAttribute("aria-busy","false");
    file("txtdownload","spacecraft.txt",text);
    el("txtdownload").hidden=!text;
    file("jsondownload","ephemeris.json",JSON.stringify(result,null,2)+"\n");
    el("command").textContent="curl -fsS '"+new URL(path,location.href)+"'";
    el("api-note").textContent="The JSON response includes motion, coverage and orbit sources. The recovery flag marks long-range forecasts. Add &format=text for coordinates and names only. Use ?sources=1 for the source list alone.";
    el("api-results").hidden=false;
  } catch(e) {
    if(signal.aborted)return;
    results.hidden=true;
    if(e===STALE)explain(el("error"),e);
    else el("error").textContent=e instanceof Notice?e.message:"Predictions are not available at the moment. Try again later.";
  }
}
function useCurrentTime() {
  el("when").value=stamp(new Date().toISOString().slice(0,19));
  predict();
}

// ---- Dialogs -----------------------------------------------------------------
function openDialog(dialog,from) {
  if(dialog.open)return;
  // Let the native dialog return focus to this control, even after a thumbnail click.
  from.focus({preventScroll:true});
  dialog.showModal();
}
for(const [id,closer,name] of [["mpcview","mpc-close","records"],["inspector","insp-close","pairs"]]) {
  const dialog=el(id);
  el(closer).onclick=()=>dialog.close();
  // The event arrives late. Leave the request alone if the dialog is open again.
  dialog.addEventListener("close",()=>{if(!dialog.open)lanes[name].cancel();});
  dialog.addEventListener("click",e=>{
    // A click on the backdrop reports the dialog itself as target, outside its box.
    const r=dialog.getBoundingClientRect();
    if(e.target===dialog&&(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom))dialog.close();
  });
}

// ---- Complete MPC files ------------------------------------------------------
let transfer="";
const utcDate = line => line.slice(15,25).replaceAll(" ","-");
function describeFile(item) {
  const used=item.fitted===item.positions?"":item.fitted
    ?" The current fit uses "+item.fitted+" of these "+plural(item.positions,"position")+"."
    :" The current fit does not use these measurements.";
  if(item.role==="survey")return ["Each position has two MPC records. ",
    reference("Code 247","https://docs.minorplanetcenter.net/mpc-ops-docs/observations/roving-observers/"),
    " denotes a roving observer. We use it for private exchange. V gives the observation and v gives the camera location. Use TTU for predictions."+used];
  return ["These records"+(item.source?" from "+item.source:"")+" retain the original observatory codes and designations."+used+" ",
    ...(item.reports||[]).flatMap(r=>[reference(r.id,r.url)," "])];
}
async function showRecords(obj,item,from) {
  const signal=lanes.records.start(), status=el("dates"), text=el("mpc");
  // A failure message can hold the focused button. Keep focus inside the dialog.
  if(status.contains(document.activeElement))text.focus({preventScroll:true});
  transfer=text.textContent="";
  el("copy").disabled=true;
  el("records").textContent=obj.name+" / "+item.label;
  el("caption").replaceChildren(...describeFile(item));
  el("download").href=query({file:item.file,release:db.release});
  el("download").download=item.file;
  status.textContent="Loading MPC records";
  openDialog(el("mpcview"),from);
  try {
    const original=await (await pinned({file:item.file},signal)).text();
    if(signal.aborted)return;
    if(!original.trim())throw Error("Empty file");
    const lines=original.replaceAll("\r","").replace(/\n+$/,"").split("\n");
    const dates=[...new Set(lines.map(utcDate).filter(t=>/^\d{4}-\d\d-\d\d$/.test(t)))].sort();
    transfer=original;
    text.textContent=lines.join("\n");
    text.scrollTop=text.scrollLeft=0;
    status.textContent=plural(item.positions,"position")+" in "+plural(lines.length,"MPC line")+
      (dates.length?", "+range(dates[0],dates.at(-1))+" UTC":"")+". Complete file in its original order.";
    el("copy").disabled=false;
  } catch(e) {
    if(!signal.aborted)explain(status,e,"The MPC file",()=>showRecords(obj,item,from));
  }
}

// ---- Image pairs -------------------------------------------------------------
const NS="http://www.w3.org/2000/svg";
const slots=[["science",0,"Discovery 1"],["science",1,"Discovery 2"],["references",0,"Reference 1"],["references",1,"Reference 2"]];
const frameOf = (pair,k) => (pair[slots[k][0]]||[])[slots[k][1]];
// A discovery frame shows its own measured position. A reference shows both.
const shownMarks = k => slots[k][0]==="science" ? [slots[k][1]] : [0,1];
// The reticle leaves the centre open so it never covers the measured source.
function mark(point,k) {
  if(!Array.isArray(point))return null;
  const [x,y]=point;
  if(!(Number.isFinite(x)&&Number.isFinite(y)&&x>=0&&x<=1&&y>=0&&y<=1))return null;
  const svg=document.createElementNS(NS,"svg");
  svg.setAttribute("class","mark m"+(k+1));
  svg.setAttribute("viewBox","-20 -20 40 40");
  svg.setAttribute("aria-hidden","true");
  svg.style.left=x*100+"%";svg.style.top=y*100+"%";
  const h=Math.SQRT1_2, arms=k?[[h,h],[h,-h],[-h,h],[-h,-h]]:[[1,0],[-1,0],[0,1],[0,-1]];
  const path=arms.map(([a,b])=>"M"+(a*8).toFixed(2)+" "+(b*8).toFixed(2)+"L"+(a*17).toFixed(2)+" "+(b*17).toFixed(2)).join("");
  for(const cls of ["halo","tick"]) {
    const p=document.createElementNS(NS,"path");
    p.setAttribute("class",cls);p.setAttribute("d",path);svg.append(p);
  }
  return svg;
}
function picture(frame,shown,alt,lazy=false) {
  const box=make("span","frame");
  const src=frame&&typeof frame.src==="string"?frame.src:"";
  if(!src.startsWith("?preview=")) {
    box.classList.add("missing");box.textContent="No preview in this release";
    return box;
  }
  const img=new Image();
  img.alt=alt;img.decoding="async";img.draggable=false;
  if(lazy)img.loading="lazy";
  img.onerror=()=>{box.classList.add("missing");box.replaceChildren("Preview could not be loaded");};
  img.src=src;
  box.append(img);
  for(const k of shown) {
    const m=mark((frame.marks||[])[k],k);
    if(m)box.append(m);
  }
  return box;
}
// The scale is arcsec per pixel of the common grid. The side is the cutout width in pixels.
function footprint(pair) {
  const ok=Number.isFinite(pair.scale)&&Number.isFinite(pair.side)&&pair.scale>0&&pair.side>0;
  return "Resampled images, "+(ok?(pair.scale*pair.side/60).toFixed(1)+" arcmin across, ":"")+"north up, east left";
}
function facts(frame,science) {
  if(!frame)return "Not included in this release";
  const out=[frame.utc?stamp(frame.utc)+" UTC":"Time not available"];
  if(frame.camera)out.push(frame.camera);
  if(science) {
    out.push(Number.isFinite(frame.snr)?"SNR "+frame.snr.toFixed(1):"SNR not available");
    out.push(Number.isFinite(frame.mag)?"mag "+frame.mag.toFixed(2):"mag not available");
  }
  return out.join(" / ");
}
let view;
const loaded=new Map();
// These buttons stay in place between pairs, so they keep the keyboard focus.
const picks=slots.map((_,k)=>{
  const pick=make("button","pick");
  pick.type="button";pick.onclick=()=>choose(k);
  return pick;
});
el("frames").append(...picks);
function showStage() {
  const k=view.frame, [group,,title]=slots[k];
  [...el("stage").children].forEach((node,i)=>{node.hidden=i!==k;});
  picks.forEach((node,i)=>node.setAttribute("aria-pressed",i===k));
  el("stage-cap").replaceChildren(make("b","",title),make("br",""),view.pair?facts(frameOf(view.pair,k),group==="science"):"");
  el("blink").textContent="Blink to "+slots[view.other][2];
}
function choose(k) {
  if(k!==view.frame){view.other=view.frame;view.frame=k;}
  showStage();
}
function blink() {
  [view.frame,view.other]=[view.other,view.frame];
  showStage();
}
// Without a pair the frames are blank, so old images never appear under a new number.
function showPair(pair) {
  const name=view.obj.name, info=el("pair-info");
  view.pair=pair;
  info.dataset.id=pair&&pair.id||"";
  info.textContent=pair?[pair.field&&"Field "+pair.field,pair.camera&&"camera "+pair.camera,footprint(pair),
    pair.inFit===true?"Used in the current fit":pair.inFit===false?"Not used in the current fit":""].filter(Boolean).join(" / "):"";
  el("stage").replaceChildren(...slots.map(([,,title],k)=>{
    const f=pair&&frameOf(pair,k), time=f&&f.utc?stamp(f.utc)+" UTC":"";
    const alt=name+" "+title.toLowerCase()+" image"+(time&&", "+time);
    const image=()=>pair?picture(f,shownMarks(k),alt):make("span","frame");
    picks[k].replaceChildren(image(),make("b","",(k+1)+". "+title+(f&&f.camera?" / "+f.camera:"")),
      make("small","",pair?time||"Not included":"\u00a0"));
    return image();
  }));
  el("measures").replaceChildren(...(pair?pair.science.slice(0,2):[]).map((f,i)=>{
    const record=f&&typeof f.mpc==="string"?f.mpc.replaceAll("\r","").replace(/\n+$/,""):"";
    return make("div","",make("h3","","Discovery "+(i+1)+" measurement"),make("p","",facts(f,true)),
      record.trim()?make("pre","",record):make("p","muted","MPC record not included with this preview."));
  }));
  showStage();
}
async function load(held=false) {
  const {obj,index}=view, {count}=obj.pairs, key=obj.cospar+"/"+index;
  const signal=lanes.pairs.start(), state=el("pair-state"), measures=el("measures");
  el("pair-pos").textContent="Pair "+(index+1)+" of "+count;
  el("pair-prev").setAttribute("aria-disabled",index===0);
  el("pair-next").setAttribute("aria-disabled",index===count-1);
  // A failure message can hold the focused button. Keep focus here for the shortcuts.
  if(state.contains(document.activeElement))picks[view.frame].focus({preventScroll:true});
  if(!loaded.has(key)) {
    measures.style.minHeight=measures.offsetHeight+"px";
    showPair(null);
    state.textContent="Loading image pair";
    try {
      // While an arrow key is held down, request only the pair where it stops.
      if(held)await new Promise(done=>setTimeout(done,150));
      if(signal.aborted)return;
      const result=await (await pinned({pair:obj.cospar,index},signal)).json();
      if(signal.aborted)return;
      if(result.release!==db.release)throw STALE;
      if(result.index!==index||!Array.isArray(result.pair.science))throw Error("Unexpected reply");
      if(loaded.size>=8)loaded.delete(loaded.keys().next().value);
      loaded.set(key,result.pair);
    } catch(e) {
      if(signal.aborted)return;
      measures.style.minHeight="";
      explain(state,e,"This image pair",()=>load());
      return;
    }
  }
  measures.style.minHeight="";
  state.textContent="";
  showPair(loaded.get(key));
}
function step(n,held=false) {
  const index=view.index+n;
  if(index<0||index>=view.obj.pairs.count)return;
  view.index=index;
  load(held);
}
function toggleMarks() {
  el("inspector").classList.toggle("nomarks",!el("marks").checked);
}
function inspect(obj,from) {
  view={obj,index:obj.pairs.count-1,pair:null,frame:0,other:1};
  el("insp-title").textContent=obj.name+" image check";
  load();
  openDialog(el("inspector"),from);
}
el("pair-prev").onclick=()=>step(-1);
el("pair-next").onclick=()=>step(1);
el("blink").onclick=blink;
el("marks").onchange=toggleMarks;
el("inspector").addEventListener("keydown",e=>{
  if(e.ctrlKey||e.metaKey||e.altKey||e.target.tagName==="PRE")return;
  const key=(e.key||"").toLowerCase();
  if(key==="arrowleft")step(-1,e.repeat);
  else if(key==="arrowright")step(1,e.repeat);
  else if(key==="b")blink();
  else if(key==="m"){el("marks").checked=!el("marks").checked;toggleMarks();}
  else if(/^[1-4]$/.test(key))choose(Number(key)-1);
  else return;
  e.preventDefault();
});

// ---- One section per spacecraft ----------------------------------------------
function peek(obj) {
  const {count,latest}=obj.pairs;
  if(!count)
    return make("p","small muted nopreview","No image previews for this spacecraft in this release.");
  const open=make("button","inspect","Inspect "+(count===1?"image pair":count+" image pairs"));
  open.type="button";
  open.setAttribute("aria-label",open.textContent+" of "+obj.name);
  open.onclick=()=>inspect(obj,open);
  const box=make("div","peek"), info=make("div","peekinfo");
  if(latest) {
    const thumbs=make("div","thumbs",...latest.science.map((f,i)=>make("span","thumb",
      picture(f,[i],obj.name+" discovery image "+(i+1)+(f.utc?", "+stamp(f.utc)+" UTC":""),true),
      make("small","",f.utc?f.utc.slice(11,19)+" UTC":"No time"))));
    thumbs.title="Inspect images";
    thumbs.onclick=()=>inspect(obj,open);
    box.append(thumbs);
    const first=latest.science[0]||{};
    info.append(make("strong","","Latest measured pair"),
      make("span","",[String(first.utc||"").slice(0,10),latest.field,latest.camera].filter(Boolean).join(", ")),
      make("span","","Resampled images, north up, east left. Crosses mark measured positions."));
  }
  info.append(open);
  box.append(info);
  return box;
}
function fileRow(obj,item) {
  const li=make("li","");
  li.dataset.key=item.key||"";
  let count=plural(item.positions,"position");
  if(!item.fitted)count+=", not in the fit";
  else if(item.fitted!==item.positions)count+=", "+item.fitted+" in the fit";
  li.append(make("span","",item.role==="historical"?item.label+" (other observers)":item.label,make("small","",count)));
  if(!item.file) {
    li.append(make("small","","File not included in this release"));
    return li;
  }
  const show=action("View",()=>showRecords(obj,item,show));
  show.setAttribute("aria-label","View MPC records, "+item.label+", "+obj.name);
  const get=make("a","","Download MPC");
  get.href=query({file:item.file,release:db.release});get.download=item.file;
  get.setAttribute("aria-label","Download MPC file, "+item.label+", "+obj.name);
  li.append(show,get);
  return li;
}
function sourceBlock(obj) {
  const {prior,seed}=obj;
  const box=make("div","sources",make("h4","","External astrometry"));
  const external=obj.collections.filter(c=>c.role==="external");
  if(!external.length)box.append(make("p","","No external astrometry in the current fit."));
  for(const c of external) {
    const reports=c.reports||[];
    const used=c.fitted===c.positions?plural(c.fitted,"position"):c.fitted+" of "+plural(c.positions,"position");
    const from=[reports.length&&plural(reports.length,"report"),c.source].filter(Boolean).join(", ");
    box.append(make("p","",used+(from?" from "+from:"")));
    if(reports.length)box.append(make("div","reports",...reports.map(r=>reference(r.id,r.url))));
  }
  if(seed)box.append(make("p","","Initial orbit from ",reference(seed.source,seed.url),seed.role?" ("+seed.role+").":"."));
  if(prior) {
    const about=[prior.type,prior.epoch_tt&&"epoch "+prior.epoch_tt+" TT",
      prior.observations_through&&"observations through "+prior.observations_through].filter(Boolean).join(", ");
    box.append(make("p","","Starting orbit from ",reference(prior.source,prior.url),
      (about?" ("+about+")":"")+(prior.role?", used as "+prior.role+".":".")));
  }
  if(obj.note)box.append(make("p","note",obj.note));
  return box;
}
function fitDetails(obj) {
  const details=make("details","",make("summary","","Stations and fit details"));
  const reports=obj.collections.filter(c=>c.role==="external").flatMap(c=>c.reports||[]);
  if(reports.length) {
    const table=make("table","",make("thead","",make("tr","",...["Original report","Dates (UTC)","Station codes"].map(t=>make("th","",t)),make("th","num","Used / total"))));
    const body=table.createTBody();
    for(const report of reports) {
      const dates=[report.first,report.last].filter(Boolean);
      body.append(make("tr","",make("td","",reference(report.id,report.url)),
        make("td","",dates.length?range(dates[0],dates.at(-1)):"Not given"),
        make("td","",(report.stations||[]).join(", ")),
        make("td","num",report.fitted==null?report.positions:report.fitted+" / "+report.positions)));
    }
    details.append(make("div","tablewrap",table));
  }
  const survey=obj.collections.find(c=>c.role==="survey");
  if(survey&&survey.fitted)details.append(make("p","","The current fit uses "+
    (survey.fitted===survey.positions?"all "+survey.positions:survey.fitted+" of "+survey.positions)+" NMW-TexasTech positions."+
    (survey.fitted!==survey.positions&&survey.fit_from_utc?" Only survey measurements since "+survey.fit_from_utc+" enter this fit.":"")));
  if(obj.epoch)details.append(make("p","","The reference epoch for the published position and velocity is "+obj.epoch+" TT."));
  if(obj.identifications)details.append(make("p","",(obj.identifications.note||"")+" ",
    reference("Project Pluto identification list",obj.identifications.url)));
  if(obj.recovery_note)details.append(make("p","",obj.recovery_note));
  const data=obj.reference_data;
  if(data)details.append(make("p","",[data.planetary_ephemeris&&"Planetary ephemeris from "+data.planetary_ephemeris+".",
    data.stations&&"Site coordinates from the "+data.stations+"."].filter(Boolean).join(" ")));
  if(obj.latest)details.append(make("p","","Latest observation used in the fit, from any observatory, "+obj.latest.slice(0,19).replace("T"," ")+" UTC."));
  return details;
}
function card(obj) {
  const section=make("section","obj",make("div","row",make("h3","",obj.name),make("span","id",obj.cospar)),peek(obj));
  section.id=anchor(obj.cospar);
  section.dataset.cospar=obj.cospar;
  section.setAttribute("aria-label",obj.name);
  if(obj.collections.length)section.append(make("ul","files",...obj.collections.map(item=>fileRow(obj,item))));
  else section.append(make("p","","No measurements for this spacecraft in this release."));
  section.append(sourceBlock(obj),fitDetails(obj));
  return section;
}
function renderPage() {
  el("release").textContent="Release "+db.release;
  const dates=db.objects.map(o=>o.suspended?"suspended":coverage(o)||"none");
  const common=db.objects.length&&coverage(db.objects[0]);
  el("about").textContent="Available UTC dates (inclusive): "+(common&&dates.every(d=>d===common)
    ? common : dates.map((d,i)=>db.objects[i].name+" "+d).join(" / "))+".";
  el("objects").replaceChildren(...db.objects.map(o=>card(o)));
  el("howto").querySelector("summary").textContent=db.method.heading;
  el("method").replaceChildren(...db.method.paragraphs.map(t=>make("p","",t)));
  el("sourcesdownload").href=query({sources:1,release:db.release});
}

renderPage();
el("search").onsubmit=e=>{e.preventDefault();predict();};
el("search").oninput=invalidate;
el("now").onclick=useCurrentTime;
copy("copy",()=>transfer,"mpc");copy("copycmd",()=>el("command").textContent,"command");
useCurrentTime();
