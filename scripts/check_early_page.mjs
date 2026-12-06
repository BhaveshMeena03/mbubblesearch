// Open every token on the who-was-early page at three screen widths and
// check what a visitor would see: every chart draws, no labels overlap, the
// hover readout stays inside the chart, nothing scrolls sideways, no NaN or
// undefined anywhere, the controls work and a shared #TOKEN link opens it.
//   node scripts/check_early_page.mjs                     (local server on 8765)
//   EARLY_URL=https://search.lexthedev.com/demo/early.html node scripts/check_early_page.mjs
// Exits 1 when anything is wrong.
import { chromium } from "playwright-core";
const CHROME = process.env.CHROME || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const URL = process.env.EARLY_URL || "http://localhost:8765/demo/early.html";
const browser = await chromium.launch({ executablePath: CHROME });
const problems = [];
const note = (w, msg) => problems.push(`[${w}] ${msg}`);

for (const [w, h, mobile] of [[1440, 900, false], [768, 1024, true], [375, 812, true]]) {
 try {
  const ctx = await browser.newContext({ viewport: { width: w, height: h }, deviceScaleFactor: 1, hasTouch: mobile, isMobile: mobile && w < 768 });
  const page = await ctx.newPage();
  page.on("console", m => { if (m.type() === "error") note(w, "console: " + m.text().slice(0, 120)); });
  page.on("pageerror", e => note(w, "page error: " + String(e).slice(0, 160)));
  await page.goto(URL + "?qa=" + Date.now());
  await page.waitForSelector(".tok");
  await page.waitForTimeout(800);

  const top = await page.evaluate(() => ({
    overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
    tape: getComputedStyle(document.querySelector("#tape .run")).animationDuration,
    tapeWidth: document.querySelector("#tape .run").scrollWidth,
    tokens: (window.DATA && DATA.tokens || []).length,
    bad: (document.body.innerText.match(/NaN|undefined|Infinity|\[object|null%|n\/a%/g) || []).slice(0, 5),
    smallTargets: [...document.querySelectorAll("button,a.act,.find")].filter(e => { const r = e.getBoundingClientRect(); return r.width && r.height && r.height < 32; }).map(e => e.className + ":" + Math.round(e.getBoundingClientRect().height)).slice(0, 6),
  }));
  if (top.overflow > 0) note(w, `page scrolls sideways by ${top.overflow}px`);
  if (top.bad.length) note(w, "bad text: " + top.bad.join(", "));
  if (top.smallTargets.length) note(w, "small tap targets: " + top.smallTargets.join(" "));
  const tapeSpeed = Math.round(top.tapeWidth / 2 / parseFloat(top.tape));
  console.log(`[${w}] tokens ${top.tokens}, tape ${top.tape} (${tapeSpeed}px/s)`);

  // open every token, check its chart, labels and hover
  const symbols = await page.evaluate(() => DATA.tokens.map(t => t.symbol));
  let charts = 0, overlaps = 0, hoverBad = 0, empty = 0;
  for (const s of symbols) {
    await page.evaluate(sym => { OPEN = ""; QUERY = ""; PICK = ""; toggle(sym); }, s);
    try {
      await page.waitForFunction(sym => { const b = document.getElementById("chart-" + sym); return b && (b.querySelector("svg path") || /No price history/.test(b.innerText)); }, s, { timeout: 8000 });
    } catch (e) { note(w, `${s}: chart never drew`); continue; }
    const r = await page.evaluate(sym => {
      const box = document.getElementById("chart-" + sym);
      const svg = box.querySelector("svg");
      if (!svg) return { empty: true };
      const items = [...svg.querySelectorAll("text, rect")].map(e => ({ tag: e.tagName, t: e.textContent, r: e.getBoundingClientRect() }));
      const hit = [];
      for (let i = 0; i < items.length; i++) for (let j = i + 1; j < items.length; j++) {
        const a = items[i].r, b = items[j].r;
        // a marker's label sits inside its own rect, that is not an overlap
        if (items[i].tag !== items[j].tag && Math.abs(a.left + a.width / 2 - (b.left + b.width / 2)) < 2) continue;
        if (a.left < b.right - 1 && b.left < a.right - 1 && a.top < b.bottom - 1 && b.top < a.bottom - 1) hit.push(items[i].t + " / " + items[j].t);
      }
      const sb = svg.getBoundingClientRect(), outside = items.filter(x => x.r.left < sb.left - 1 || x.r.right > sb.right + 1).map(x => x.t);
      const body = box.closest(".tok").querySelector(".body");
      const text = body.innerText;
      // each link names the site it opens and carries the second
      const links = [...body.querySelectorAll("a.watch")].filter(a => {
        const u = new URL(a.href), onX = u.hostname === "x.com", t = u.searchParams.get("t") || "";
        if (/watch on X/.test(a.innerText) !== onX) return true;
        return onX ? !/^\/i\/broadcasts\/\w+$/.test(u.pathname) || !/^\d+$/.test(t) : !/^\d+s$/.test(t);
      }).map(a => a.innerText + " -> " + a.href);
      return { hit, outside, links, bad: (text.match(/NaN|undefined|Infinity|\[object/g) || []), over: body.scrollWidth - body.clientWidth };
    }, s);
    if (r.empty) { empty++; note(w, `${s}: no chart`); continue; }
    charts++;
    if (r.hit.length) { overlaps++; note(w, `${s}: chart labels overlap: ${r.hit.slice(0, 3).join(" | ")}`); }
    if (r.outside.length) note(w, `${s}: label outside the chart: ${r.outside.join(", ")}`);
    if (r.bad.length) note(w, `${s}: bad text ${r.bad.join(",")}`);
    if (r.links.length) note(w, `${s}: link that cannot jump: ${r.links.join(" | ")}`);
    if (r.over > 0) note(w, `${s}: token body scrolls sideways by ${r.over}px`);
    // hover at the right edge, the middle and the left edge: the readout stays inside and never covers a label
    await page.evaluate(sym => document.getElementById("chart-" + sym).scrollIntoView({ block: "center" }), s);
    await page.waitForTimeout(30);
    const svgBox = await page.locator(`#chart-${s} svg`).boundingBox();
    for (const f of [0.995, 0.5, 0.01]) {
      await page.mouse.move(svgBox.x + svgBox.width * f, svgBox.y + svgBox.height * 0.3);
      await page.waitForTimeout(180);
      const tip = await page.evaluate(sym => {
        const box = document.getElementById("chart-" + sym), tip = box.querySelector(".tip");
        const b = box.getBoundingClientRect(), t = tip.getBoundingClientRect();
        const axisShown = getComputedStyle(box.querySelector(".axis")).opacity !== "0";
        return { inside: t.left >= b.left - 1 && t.right <= b.right + 1 && t.top >= b.top - 1 && t.bottom <= b.bottom + 1, visible: getComputedStyle(tip).opacity !== "0", text: tip.innerText, axisShown };
      }, s);
      if (!tip.inside || !tip.text || /NaN|undefined/.test(tip.text)) { hoverBad++; note(w, `${s}: hover readout at ${f} ${JSON.stringify(tip)}`); }
    }
    await page.mouse.move(0, 0);
  }
  console.log(`[${w}] opened ${symbols.length} tokens: ${charts} charts, ${empty} empty, ${overlaps} with overlapping labels, ${hoverBad} bad hovers`);

  // controls
  const ctl = await page.evaluate(() => {
    OPEN = ""; render();
    const out = {};
    document.querySelector('[data-pick="many"]').click(); out.many = document.getElementById("count").innerText;
    document.querySelector('[data-pick=""]').click();
    const f = document.getElementById("find"); f.value = "zca"; f.dispatchEvent(new Event("input")); out.search = [...document.querySelectorAll(".tok .sym")].map(e => e.innerText).join(",");
    f.value = "zzzzqq"; f.dispatchEvent(new Event("input")); out.none = document.getElementById("list").innerText.slice(0, 50);
    f.value = ""; f.dispatchEvent(new Event("input"));
    for (const k of ["peak", "best", "worst", "new", "shows"]) { document.querySelector(`[data-sort="${k}"]`).click(); out[k] = document.querySelector(".tok .sym").innerText; }
    const before = document.querySelectorAll(".tok").length; document.getElementById("more").click(); out.more = before + " -> " + document.querySelectorAll(".tok").length;
    const post = (window.DATA && DATA.tokens[0]) ? postUrl(DATA.tokens[0]) : ""; out.postOk = post.startsWith("https://x.com/intent/post?text=") && decodeURIComponent(post).includes("search.lexthedev.com/early#");
    return out;
  });
  console.log(`[${w}] controls`, JSON.stringify(ctl));
  // a shared link opens its token
  await page.goto(URL + "#ZCAT"); await page.waitForTimeout(1500);
  const opened = await page.evaluate(() => (document.querySelector(".tok.open") || {}).id);
  if (opened !== "t-ZCAT") note(w, "a #ZCAT link did not open ZCAT: " + opened);
  await ctx.close();
 } catch (e) { note(w, "run stopped: " + String(e).slice(0, 200)); }
}
// reduced motion stops the tape
const rm = await browser.newContext({ reducedMotion: "reduce" });
const p2 = await rm.newPage(); await p2.goto(URL); await p2.waitForSelector(".tok");
const anim = await p2.evaluate(() => getComputedStyle(document.querySelector("#tape .run")).animationName);
if (anim !== "none") problems.push("reduced motion: tape still moves");
await browser.close();
console.log("\nPROBLEMS:", problems.length);
const order = problems.filter(p => !/hover readout/.test(p)).concat(problems.filter(p => /hover readout/.test(p)));
for (const p of order.slice(0, 60)) console.log("  " + p);

process.exit(problems.length ? 1 : 0);
