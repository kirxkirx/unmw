"use strict";
// Browser check of the published page.
//   CHROME=/path/to/chrome node browser.cjs http://127.0.0.1:8000/cgi-bin/unmw/spacecraft.py
// The first part reads the release behind that URL. The second part keeps the served page and
// supplies its own data and replies, so races, failures and a changed release are repeatable.
const assert=require("node:assert/strict");
const {chromium}=require("playwright-core");

const address=process.argv[2]||process.env.URL, {CHROME}=process.env;
if(!address||!CHROME) {
  console.error("Usage: CHROME=/path/to/chrome node browser.cjs LOCAL_URL");
  process.exit(2);
}

async function start(browser) {
  const page=await browser.newPage({viewport:{width:1280,height:900}});
  const t={page,asked:[],errors:[]};
  page.on("request",r=>t.asked.push(new URL(r.url())));
  page.on("pageerror",e=>t.errors.push(e.message));
  t.text=id=>page.textContent("#"+id);
  t.count=name=>t.asked.filter(u=>u.searchParams.has(name)).length;
  t.until=(what,test,arg)=>page.waitForFunction(test,arg,{timeout:8000})
    .catch(()=>{throw Error("Timed out waiting for "+what);});
  t.says=(id,words)=>t.until(`"${words}" in #${id}`,([i,w])=>document.getElementById(i).textContent.includes(w),[id,words]);
  // A prediction ends with a filled table or with an error in its place.
  t.answered=()=>t.until("a prediction",()=>{
    const results=document.getElementById("results");
    return results.hidden?document.getElementById("error").textContent:results.getAttribute("aria-busy")==="false";
  });
  t.complete=()=>t.until("four images",()=>{
    const images=[...document.querySelectorAll("#stage img")];
    return images.length===4&&images.every(i=>i.complete&&i.naturalWidth);
  });
  return t;
}

// ---- The served release --------------------------------------------------------
async function served(t) {
  const {page}=t;
  const response=await page.goto(address,{waitUntil:"load"});
  assert.equal(response.status(),200);
  const html=await response.text();
  assert.ok(/^[\x00-\x7f]*$/.test(html),"The page is not ASCII");
  assert.ok(!/provisional|\bdemo\b|historical example/i.test(html)&&!html.includes("VaST"),"Unwanted wording");
  assert.ok(!/\d{4} \d\d \d\d\.\d{4}/.test(html),"The page contains MPC records");

  await t.answered();
  assert.equal(await t.text("error"),"");
  const release=await page.evaluate(()=>({keys:Object.keys(db).sort(),objects:db.objects.map(o=>
    ({cospar:o.cospar,count:o.pairs.count,file:o.collections.some(c=>c.file)}))}));
  assert.deepEqual(release.keys,["method","objects","release","sites"]);
  const first=t.asked.find(u=>u.searchParams.has("site")).searchParams;
  assert.equal(first.get("site"),"TTU");
  assert.ok(Math.abs((Number(first.get("jd"))-2440587.5)*86400000-Date.now())<300000,"The form does not start at the current time");
  assert.equal(await page.locator("#positionsbody tr").count(),release.objects.length);
  assert.equal(t.count("pair")+t.count("file"),0);
  assert.ok(t.count("preview")<=2*release.objects.filter(o=>o.count).length,"Too many images at start");

  const imaged=release.objects.find(o=>o.count);
  if(imaged) {
    await page.click(`[data-cospar="${imaged.cospar}"] .inspect`);
    await t.complete();
    assert.equal(await t.text("pair-pos"),`Pair ${imaged.count} of ${imaged.count}`);
    if(imaged.count>1) {
      await page.click("#pair-prev");
      await t.complete();
      assert.equal(await t.text("pair-pos"),`Pair ${imaged.count-1} of ${imaged.count}`);
    }
    await page.click("#insp-close");
  } else console.log("Skipped the served image pairs. This release has none.");

  const listed=release.objects.find(o=>o.file);
  if(listed) {
    await page.click(`[data-cospar="${listed.cospar}"] .files button`);
    await t.says("dates","original order");
    const link=new URL(await page.getAttribute("#download","href"),address);
    const original=await (await page.request.get(link.href)).text();
    assert.equal(await t.text("mpc"),original.replaceAll("\r","").replace(/\n+$/,""));
  } else console.log("Skipped the served MPC files. This release has none.");
  assert.ok(t.asked.every(u=>u.origin===new URL(address).origin),"The page contacted another host");
  return html;
}

// ---- Repeatable data and replies -------------------------------------------------
const RELEASE="check-1";
const frame=(i,k)=>({src:`?preview=p${i}-${k}.webp&release=${RELEASE}`,utc:`2026-12-0${i+1}T01:50:1${k}.000Z`,
  camera:"Q1",snr:12,mag:14.25,mpc:`RECORD ${i}-${k}`,marks:[[0.4,0.5],[0.6,0.5]]});
const pair=i=>({id:"pair-"+i,field:"Field-"+i,camera:"Q1",scale:6,side:64,inFit:i>0,
  science:[frame(i,0),frame(i,1)],references:[frame(i,2),frame(i,3)]});
const target=(name,cospar,count)=>({name,cospar,start:2461390.5,end:2461410.5,latest:"2026-12-28T01:50:14.784Z",
  suspended:false,note:"",pairs:count?{count,latest:{field:"Field",camera:"Q1",science:pair(count-1).science}}:{count},
  collections:[{key:"survey",role:"survey",label:"NMW-TexasTech",file:cospar+".mpc",positions:2,fitted:2,source:"NMW-TexasTech"}]});
const data={release:RELEASE,sites:["TTU","500"],method:{heading:"How positions are calculated",paragraphs:["Text."]},
  objects:[target("Alpha","2001-001A",5),target("Beta","2002-002B",0),target("Gamma","2003-003C",1)]};
const states=[{status:"warning_only",recovery:true,ra:"05:00:00.000",dec:"+45:00:00.00",speed_as_min:1.234},{status:"outside_validity"},{status:"suspended"}];
const json=body=>({contentType:"application/json",body:JSON.stringify(body)});
function standard(q,html) {
  const index=Number(q.get("index"));
  if(q.has("site"))return json({release:RELEASE,epochs:[{targets:data.objects.map((o,i)=>({...o,...states[i]}))}]});
  if(q.has("pair"))return json({release:RELEASE,index,pair:pair(index)});
  if(q.has("file"))return {contentType:"text/plain",body:"RECORD "+q.get("file")+"\r\n"};
  if(q.has("preview"))return {contentType:"image/svg+xml",body:'<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"/>'};
  return {contentType:"text/html",body:html};
}
function gate() {
  let open;
  const wait=new Promise(done=>{open=done;});
  return {wait,open};
}

async function repeatable(t,html) {
  const {page}=t, alpha='[data-cospar="2001-001A"]', beta='[data-cospar="2002-002B"]';
  let special=()=>undefined, slow;
  await page.route("**/*",async route=>{
    const q=new URL(route.request().url()).searchParams, answer=await special(q);
    // The page may have cancelled a delayed request already.
    await (answer==="offline"?route.abort():route.fulfill(answer||standard(q,html))).catch(()=>{});
  });
  const predict=async(site,when)=>{
    await page.fill("#site",site);
    if(when)await page.fill("#when",when);
    await page.click("button.action");
    await t.answered();
  };
  await page.goto(address);
  await t.answered();
  const panels=page.locator("#objects .obj");
  assert.equal(await panels.count(),data.objects.length);
  assert.ok(await panels.evaluateAll(items=>items.every(item=>item.clientWidth===item.parentElement.clientWidth)),
    "Each spacecraft should occupy a full row on desktop");

  // Start with two thumbnails per spacecraft and nothing else from the pairs.
  await page.locator(".obj").last().scrollIntoViewIfNeeded();
  await t.until("thumbnails",()=>{
    const images=[...document.querySelectorAll(".thumb img")];
    return images.length===4&&images.every(i=>i.complete&&i.naturalWidth);
  });
  assert.deepEqual([...new Set(t.asked.map(u=>u.searchParams.get("preview")).filter(Boolean))].sort(),
    ["p0-0.webp","p0-1.webp","p4-0.webp","p4-1.webp"]);
  assert.equal(t.count("pair")+t.count("file"),0);
  assert.equal(await page.getAttribute("#sourcesdownload","href"),"?sources=1&release="+RELEASE);

  // Every status, a Julian date and the current time.
  const rows=await page.locator("#positionsbody tr").allTextContents();
  assert.match(rows[0],/Alpha.*05:00:00\.000.*1\.23/);
  assert.match(rows[0],/2026-12-28 01:50.*Long-range forecast/);
  assert.ok(await page.isVisible("#caution"));
  assert.equal(await t.text("about"),"Available UTC dates (inclusive): 2026-12-16 to 2027-01-04.");
  assert.match(rows[1],/Outside coverage\. Available 2026-12-16 to 2027-01-04 UTC/);
  assert.match(rows[2],/suspended/);
  states[0].recovery=false;
  await predict("TTU","2461402.57656");
  assert.ok(await page.isHidden("#caution"));
  assert.match(await t.text("epoch"),/2026-12-28 01:50:14\.784 UTC/);
  await page.click("#now");
  await t.answered();
  const entered=Date.parse((await page.inputValue("#when")).replace(" ","T")+"Z");
  assert.ok(Math.abs(entered-Date.now())<60000,"The button does not enter the current time");

  // A late reply must not replace a newer prediction.
  slow=gate();
  special=async q=>{if(q.get("site")==="500")await slow.wait;};
  await page.fill("#site","500");
  await page.click("button.action");
  await predict("C32");
  slow.open();
  await page.waitForTimeout(200);
  assert.match(await t.text("epoch"),/^C32/);
  assert.match(await t.text("command"),/site=C32/);

  // Failed predictions leave no table behind.
  for(const [answer,message] of [[{status:400},/Try TTU or 500\./],[{status:503},/not available/],
    ["offline",/not available/],[json({release:"check-2",epochs:[]}),/release has changed/]]) {
    special=q=>q.has("site")?answer:undefined;
    await predict("TTU");
    assert.match(await t.text("error"),message);
    assert.equal(await page.isVisible("#results"),false);
  }
  special=()=>undefined;
  const queries=t.count("site");
  await predict("TTU","2026-02-30 00:00");
  assert.match(await t.text("error"),/Enter a UTC time/);
  assert.equal(t.count("site"),queries);

  // Inspector controls and shortcuts.
  const shown=i=>t.until("pair "+i,id=>document.getElementById("pair-info").dataset.id===id,"pair-"+i);
  await page.click(alpha+" .inspect");
  await shown(4);
  await t.complete();
  assert.match(await t.text("pair-info"),/Resampled images, .*north up, east left/);
  assert.equal(await page.getAttribute(".stage .compass","aria-label"),"North up, east left");
  assert.match(await page.locator(alpha+" .peekinfo").innerText(),/Resampled images, north up, east left/);
  assert.equal(await t.text("pair-pos"),"Pair 5 of 5");
  assert.equal(await page.getAttribute("#pair-next","aria-disabled"),"true");
  assert.deepEqual(await page.locator("#measures pre").allTextContents(),["RECORD 4-0","RECORD 4-1"]);
  assert.equal(await page.locator("#stage .frame:visible").count(),1);
  assert.match(await t.text("stage-cap"),/^Discovery 1/);
  assert.equal(await t.text("blink"),"Blink to Discovery 2");
  await page.click("#blink");
  assert.match(await t.text("stage-cap"),/^Discovery 2/);
  await page.keyboard.press("b");
  assert.match(await t.text("stage-cap"),/^Discovery 1/);
  await page.keyboard.press("3");
  assert.match(await t.text("stage-cap"),/^Reference 1/);
  await page.keyboard.press("b");
  assert.match(await t.text("stage-cap"),/^Discovery 1/);
  assert.equal(await t.text("blink"),"Blink to Reference 1");
  await page.keyboard.press("m");
  assert.equal(await page.isChecked("#marks"),false);
  assert.equal(await page.locator("#stage .mark:visible").count(),0);
  await page.keyboard.press("m");
  assert.equal(await page.locator("#stage .mark:visible").count(),1);

  // The selected frame keeps the focus. A pair seen before needs no request.
  await page.click("#frames button:nth-child(2)");
  await page.keyboard.press("ArrowLeft");
  await shown(3);
  assert.equal(await page.evaluate(()=>picks.indexOf(document.activeElement)),1);
  assert.match(await t.text("stage-cap"),/^Discovery 2/);
  const pairs=t.count("pair");
  await page.click("#pair-next");
  await shown(4);
  await page.click("#pair-prev");
  await shown(3);
  assert.equal(t.count("pair"),pairs);

  // A late pair must not replace the one on screen.
  slow=gate();
  special=async q=>{if(q.get("index")==="2")await slow.wait;};
  await page.keyboard.press("ArrowLeft");
  assert.equal(await page.locator("#stage img").count(),0);
  await page.keyboard.press("ArrowLeft");
  await shown(1);
  slow.open();
  await page.waitForTimeout(200);
  assert.equal(await t.text("pair-pos"),"Pair 2 of 5");
  assert.match(await t.text("pair-info"),/Field-1/);

  // A failed pair can be repeated and leaves the shortcuts working.
  special=q=>q.has("pair")?{status:503}:undefined;
  await page.keyboard.press("ArrowLeft");
  await t.says("pair-state","could not be loaded");
  assert.equal(await page.locator("#stage img").count(),0);
  special=()=>undefined;
  await page.click("#pair-state button");
  await shown(0);
  assert.equal(await page.getAttribute("#pair-prev","aria-disabled"),"true");
  await page.keyboard.press("ArrowRight");
  await shown(1);

  // Never show a pair from another release.
  special=q=>q.has("pair")?json({release:"check-2",index:2,pair:pair(2)}):undefined;
  await page.keyboard.press("ArrowRight");
  await t.says("pair-state","release has changed");
  assert.equal(await page.locator("#stage img").count(),0);
  await page.keyboard.press("Escape");
  await t.until("focus on the button that opened the inspector",()=>document.activeElement.className==="inspect");

  // MPC files load on request. Closing the dialog drops a late file.
  slow=gate();
  special=async q=>{if(q.get("file")==="2001-001A.mpc")await slow.wait;};
  await page.click(alpha+" .files button");
  assert.equal(await page.isDisabled("#copy"),true);
  await page.click("#mpc-close");
  await page.click(beta+" .files button");
  await t.says("mpc","RECORD 2002-002B.mpc");
  slow.open();
  await page.waitForTimeout(200);
  assert.equal(await t.text("mpc"),"RECORD 2002-002B.mpc");
  assert.equal(await page.isDisabled("#copy"),false);
  assert.equal(await page.getAttribute("#download","href"),"?file=2002-002B.mpc&release="+RELEASE);
  await page.click("#mpc-close");
  special=q=>q.has("file")?{status:404}:undefined;
  await page.click(alpha+" .files button");
  await t.says("dates","could not be loaded");
  assert.equal(await t.text("mpc"),"");
  special=()=>undefined;
  await page.click("#dates button");
  await t.says("mpc","RECORD 2001-001A.mpc");
  await page.click("#mpc-close");

  // Nothing is cut off on a narrow screen.
  await page.setViewportSize({width:390,height:800});
  assert.ok(await page.evaluate(()=>document.documentElement.scrollWidth<=document.documentElement.clientWidth),"The page is too wide");
  await page.click(alpha+" .thumbs");
  await shown(4);
  assert.equal(await t.text("blink"),"Blink to Discovery 2");
  assert.ok(await page.evaluate(()=>el("inspector").scrollWidth<=el("inspector").clientWidth),"The inspector is too wide");
}

(async()=>{
  const browser=await chromium.launch({executablePath:CHROME});
  try {
    const live=await start(browser), html=await served(live);
    const page=html.replace(/^const db=.*;$/m,()=>"const db="+JSON.stringify(data)+";");
    assert.notEqual(page,html);
    const local=await start(browser);
    await repeatable(local,page);
    assert.deepEqual([...live.errors,...local.errors],[]);
  } finally {await browser.close();}
  console.log("Browser checks passed");
})().catch(e=>{console.error(e);process.exitCode=1;});
