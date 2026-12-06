// Records the who-was-early demo video, frame by frame.
//
//   node scripts/make_early_demo.mjs            ~/Desktop/who-was-early-demo.mp4 (2560x1440, 60 fps)
//                                               and a 1080p copy beside it
//   node scripts/make_early_demo.mjs --draft    small and quick, to check the timing
//   node scripts/make_early_demo.mjs --loose    print where the pointer rests on words or darts, do not stop for it
//   EARLY_SITE=http://localhost:8765 node scripts/make_early_demo.mjs
//
// Nothing is filmed in real time. Every frame is a lossless screenshot of a
// set moment: the page's own animations are stepped by hand, the pointer and
// the captions are drawn into the page, and the numbers in the captions are
// read off the board on screen. Run it twice and the frames are the same.

import { chromium } from "playwright-core";
import { execFileSync, spawn } from "child_process";
import { existsSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "fs";
import { homedir, tmpdir } from "os";
import { dirname, join } from "path";
import { fileURLToPath } from "url";

const ROOT = join(dirname(fileURLToPath(import.meta.url)), "..");
const DRAFT = process.argv.includes("--draft");
const SITE = process.env.EARLY_SITE || "https://search.lexthedev.com";
const REPO = "github.com/BhaveshMeena03/mbubblesearch";
const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const CURSORS = "/System/Library/Frameworks/ApplicationServices.framework/Versions/A/Frameworks/" +
  "HIServices.framework/Versions/A/Resources/cursors";
const W = 1280, H = 720, BAR = 88, VIEW = H - BAR;   // the caption bar covers the bottom BAR pixels
const FPS = DRAFT ? 20 : 60, SCALE = DRAFT ? 1 : 2;
const WORK = join(tmpdir(), DRAFT ? "early_demo_draft" : "early_demo");
const OUT = join(homedir(), "Desktop", DRAFT ? "who-was-early-draft.mp4" : "who-was-early-demo.mp4");
const READ_SPEED = 17;   // a caption stays up at least this many characters a second
const REST = 0.6;        // a pointer still for this many seconds is at rest,
const REST_COVER = 0.015; // and at rest no more than this share of it may lie over words
const SWIFT = 2700;      // the pointer glides no faster than this, in pixels a second

// ---------------------------------------------------------------- pointers

const ARROW = "data:image/svg+xml;base64," + Buffer.from(
  '<svg xmlns="http://www.w3.org/2000/svg" width="28" height="28" viewBox="0 0 28 28">' +
  '<polygon fill="#fff" points="8.2,20.9 8.2,4.9 19.8,16.5 13,16.5 12.6,16.6"/>' +
  '<polygon fill="#fff" points="17.3,21.6 13.7,23.1 9,12 12.7,10.5"/>' +
  '<rect x="12.5" y="13.6" transform="matrix(0.9221 -0.3871 0.3871 0.9221 -5.7605 6.5909)" width="2" height="8"/>' +
  '<polygon points="9.2,7.3 9.2,18.5 12.2,15.6 12.6,15.5 17.4,15.5"/></svg>').toString("base64");

// the system's own pointing hand, when this Mac has it
function hand() {
  const pdf = [join(CURSORS, "macos27", "pointinghand"), join(CURSORS, "pointinghand")]
    .map(d => join(d, "cursor.pdf")).find(existsSync);
  if (!pdf) return null;
  const png = join(WORK, "hand.png");
  execFileSync("sips", ["-s", "format", "png", "-Z", "128", pdf, "--out", png], { stdio: "ignore" });
  const plist = readFileSync(join(dirname(pdf), "info.plist"), "utf8");
  const hot = k => Number((plist.match(new RegExp(`<key>${k}</key>\\s*<real>([\\d.]+)</real>`)) || [])[1] || 0);
  return { src: "data:image/png;base64," + readFileSync(png).toString("base64"), size: 32, x: hot("hotx"), y: hot("hoty") };
}

// ---------------------------------------------------- what runs in the page

// Draws the caption bar, the pointer and the end card over a page, and
// hands back one function that sets a frame.
async function stage(o) {
  const b64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0)).buffer;
  for (const [name, data, weight] of [["DemoInter", o.inter, "100 900"], ["DemoSerif", o.serif, "400"]]) {
    const face = new FontFace(name, b64(data), { weight });
    document.fonts.add(face);
    await face.load();
  }
  await Promise.all([...document.fonts].map(f => f.load().catch(() => {})));
  await document.fonts.ready;

  const page = document.createElement("style");
  page.textContent = `html{scroll-behavior:auto!important}
    body{padding-bottom:${o.pad + o.bar}px!important}
    input{caret-color:transparent!important}`;
  document.head.appendChild(page);

  const host = document.createElement("div");
  host.style.cssText = "position:fixed;inset:0;z-index:2147483647;pointer-events:none";
  document.documentElement.appendChild(host);
  const root = host.attachShadow({ mode: "open" });
  root.innerHTML = `<style>
    *{box-sizing:border-box;margin:0;padding:0}
    .bar{position:fixed;left:0;right:0;bottom:0;height:${o.bar}px;background:#0d0c0a;
      border-top:1px solid #2b2822;display:grid;grid-template-columns:316px 648px 316px;align-items:center}
    .where{padding-left:28px;white-space:nowrap;
      font:500 10.5px/1 ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.03em;color:#9a927f}
    .where i{display:inline-block;width:6px;height:6px;border-radius:50%;background:#c6f432;
      margin-right:9px;vertical-align:1px}
    .cap{text-align:center;font:500 20.5px/1.36 DemoInter,sans-serif;
      letter-spacing:-.006em;color:#f1ecdf;text-wrap:balance}
    .cap b{font-weight:600;color:#c6f432}
    .status{position:fixed;left:0;bottom:${o.bar}px;max-width:940px;padding:5px 10px 5px 9px;
      background:#1b1915;border:1px solid #2b2822;border-left:0;border-bottom:0;border-radius:0 6px 0 0;
      font:400 12.5px/1.3 DemoInter,sans-serif;color:#cfc8b6;white-space:nowrap;overflow:hidden;
      text-overflow:ellipsis;display:none}
    .ring{position:fixed;left:0;top:0;width:44px;height:44px;margin:-22px 0 0 -22px;border-radius:50%;
      border:2px solid #c6f432;opacity:0}
    .cur{position:fixed;left:0;top:0;display:block;filter:drop-shadow(0 1px 1.6px rgba(0,0,0,.5))}
    .veil{position:fixed;inset:0;background:#0d0c0a;opacity:0;display:flex;flex-direction:column;
      align-items:center;justify-content:center;text-align:center}
    .veil::before{content:"";position:absolute;inset:0;
      background:radial-gradient(900px 460px at 50% 0%,rgba(198,244,50,.09),transparent 62%)}
    .end{position:relative;opacity:0}
    .end .k{font:600 12px/1 ui-monospace,SFMono-Regular,Menlo,monospace;letter-spacing:.3em;
      text-transform:uppercase;color:#c6f432}
    .end h1{font:400 84px/1.04 DemoSerif,Georgia,serif;letter-spacing:-.015em;color:#f1ecdf;margin:26px 0 22px}
    .end h1 em{color:#c6f432}
    .end p{font:400 19px/1.5 DemoInter,sans-serif;color:#9a927f}
    .end p b{color:#f1ecdf;font-weight:500}
    .end .f{margin-top:44px;font:500 13px/1.9 ui-monospace,SFMono-Regular,Menlo,monospace;
      letter-spacing:.08em;color:#9a927f}
  </style>
  <div class="status"></div>
  <div class="bar"><span class="where"></span><p class="cap"></p></div>
  <div class="ring"></div><img class="cur" alt="">
  <div class="veil"><div class="end">${o.end}</div></div>`;
  const $ = s => root.querySelector(s);
  const cap = $(".cap"), where = $(".where"), status = $(".status");
  const ring = $(".ring"), cur = $(".cur"), veil = $(".veil"), end = $(".end");

  const kinds = { arrow: { src: o.arrow, size: 28, x: 8.2, y: 4.9 } };
  if (o.hand) kinds.hand = o.hand;
  await Promise.all(Object.values(kinds).map(k => { const i = new Image(); i.src = k.src; return i.decode(); }));
  let shown = "", capText = null;

  // each pointer's own outline, as points measured from its tip
  const outline = {};
  for (const [name, k] of Object.entries(kinds)) {
    const side = Math.round(k.size * o.grow), sheet = document.createElement("canvas"), img = new Image();
    img.src = k.src;
    await img.decode();
    sheet.width = sheet.height = side;
    const pen = sheet.getContext("2d");
    pen.drawImage(img, 0, 0, side, side);
    const px = pen.getImageData(0, 0, side, side).data;
    outline[name] = [];
    for (let y = 0; y < side; y++) for (let x = 0; x < side; x++) {
      if (px[(y * side + x) * 4 + 3] > 128) outline[name].push([x + 0.5 - k.x * o.grow, y + 0.5 - k.y * o.grow]);
    }
  }
  // The letters a resting pointer is drawn over, and how much of the pointer
  // that is. A letter's ink is taken as the middle of the box it is set in.
  function covers(s, kind) {
    const pts = outline[kind].map(([dx, dy]) => [s.x + dx, s.y + dy]), on = new Set();
    const l = Math.min(...pts.map(q => q[0])), r = Math.max(...pts.map(q => q[0]));
    const t = Math.min(...pts.map(q => q[1])), b = Math.max(...pts.map(q => q[1]));
    const walk = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT), one = document.createRange();
    let text = "";
    for (let node; (node = walk.nextNode());) {
      const el = node.parentElement, room = el && node.data.trim() ? el.getBoundingClientRect() : null;
      if (!room || room.right < l || room.left > r || room.bottom < t || room.top > b) continue;
      if (!el.checkVisibility({ opacityProperty: true, visibilityProperty: true })) continue;
      for (let i = 0; i < node.data.length; i++) {
        if (!node.data[i].trim()) continue;
        one.setStart(node, i);
        one.setEnd(node, i + 1);
        const c = one.getBoundingClientRect(), h = c.height;
        if (!c.width || c.right < l || c.left > r || c.bottom < t || c.top > b) continue;
        const top = document.elementFromPoint((c.left + c.right) / 2, (c.top + c.bottom) / 2);
        if (!top || !(el.contains(top) || top.contains(el))) continue;   // something else is drawn over it
        let hit = false;
        pts.forEach(([x, y], n) => {
          if (x > c.left + 0.5 && x < c.right - 0.5 && y > c.top + h * 0.2 && y < c.bottom - h * 0.16) { on.add(n); hit = true; }
        });
        if (hit) text += node.data[i];
      }
    }
    return { share: on.size / pts.length, text };
  }

  // a link's address as the corner of a browser shows it, with %20 and the like spelled out
  const spelled = href => {
    const bare = href.replace(/^https?:\/\//, "");
    try { return decodeURIComponent(bare).replace(/\s+/g, " "); } catch { return bare; }
  };
  const born = new WeakMap();   // animation -> the frame time it was first seen at
  const ready = new WeakSet();  // pictures already decoded

  window.__demo = async s => {
    if (Math.abs(window.scrollY - s.scroll) > 0.01) window.scrollTo(0, s.scroll);

    if (capText !== s.cap) { cap.innerHTML = s.cap; capText = s.cap; }
    cap.style.opacity = s.capOpacity;
    where.innerHTML = s.where ? "<i></i><span>" + s.where + "</span>" : "";
    veil.style.opacity = s.veil;
    end.style.opacity = s.end;

    // the pointer, as a hand over anything that can be pressed
    const under = document.elementFromPoint(s.x, s.y);
    const link = under && under.closest ? under.closest("a[href]") : null;
    const press = under && under.closest ? under.closest("a[href],button,summary,[role=button]") : null;
    const kind = press && kinds.hand ? "hand" : "arrow", k = kinds[kind];
    if (shown !== kind) { cur.src = k.src; cur.width = cur.height = k.size * o.grow; shown = kind; }
    cur.style.transformOrigin = `${k.x * o.grow}px ${k.y * o.grow}px`;
    cur.style.transform = `translate(${s.x - k.x * o.grow}px,${s.y - k.y * o.grow}px) scale(${s.press})`;
    cur.style.opacity = s.veil > 0.5 ? 0 : 1;
    status.style.display = link && s.veil === 0 ? "block" : "none";
    if (link) status.textContent = spelled(link.href);

    ring.style.opacity = s.ring ? 0.9 * (1 - s.ring.p) : 0;
    if (s.ring) ring.style.transform = `translate(${s.ring.x}px,${s.ring.y}px) scale(${0.25 + 0.75 * s.ring.p})`;

    // a picture is on film only once it is decoded
    const late = [...document.images].filter(i => {
      if (ready.has(i)) return false;
      const r = i.getBoundingClientRect();
      return r.bottom > -200 && r.top < innerHeight + 200 && r.width > 0;
    });
    await Promise.race([
      Promise.all(late.map(i => i.decode().then(() => ready.add(i), () => ready.add(i)))),
      new Promise(r => setTimeout(r, 5000)),
    ]);

    // the page's own motion, moved to this frame's time
    for (const a of document.getAnimations()) {
      if (a.timeline !== document.timeline) continue;   // tied to scrolling, not to the clock
      if (a.animationName === "tape") { a.pause(); a.currentTime = s.ms; continue; }
      if (!born.has(a)) { born.set(a, s.ms); a.pause(); }
      const at = s.ms - born.get(a), until = a.effect ? a.effect.getComputedTiming().endTime : 0;
      if (Number.isFinite(until) && at >= until) a.finish(); else a.currentTime = at;
    }

    const wrong = [];
    if (document.fonts.status !== "loaded") wrong.push("a font is still loading");
    const label = where.lastElementChild ? where.lastElementChild.getBoundingClientRect().right : 0;
    if (label > cap.getBoundingClientRect().left - 6) wrong.push("the address runs under the caption");
    if (cap.scrollHeight > o.bar - 16) wrong.push("the caption does not fit its bar: " + s.cap);
    for (const w of document.querySelectorAll(".chart .wait, .list > .empty")) wrong.push(w.textContent.trim());
    await new Promise(r => requestAnimationFrame(r));
    return { scroll: window.scrollY, wrong, rest: s.look && s.veil < 0.5 ? covers(s, kind) : null };
  };
}

// ------------------------------------------------------------- the camera

rmSync(WORK, { recursive: true, force: true });
mkdirSync(WORK, { recursive: true });

const browser = await chromium.launch({ executablePath: CHROME });
const context = await browser.newContext({
  viewport: { width: W, height: H }, deviceScaleFactor: SCALE, colorScheme: "dark", bypassCSP: true,
});
const page = await context.newPage();
const cdp = await context.newCDPSession(page);

// The window has to be as big as the view, or its lower edge is never drawn.
const pngSize = data => { const b = Buffer.from(data.slice(0, 64), "base64"); return [b.readUInt32BE(16), b.readUInt32BE(20)]; };
const { windowId, bounds } = await cdp.send("Browser.getWindowForTarget");
const [drawnW, drawnH] = pngSize((await cdp.send("Page.captureScreenshot", { format: "png" })).data);
await cdp.send("Browser.setWindowBounds", { windowId, bounds: { width: W + bounds.width - drawnW, height: H + bounds.height - drawnH } });
const fitted = pngSize((await cdp.send("Page.captureScreenshot", { format: "png" })).data);
if (fitted[0] !== W || fitted[1] !== H) throw new Error(`the window draws ${fitted.join("x")}, not ${W}x${H}`);

const st = { x: 1010, y: 236, scroll: 0, cap: "", capOpacity: 0, where: "", press: 1, ring: null, veil: 0, end: 0, ms: 0 };
const order = [];        // for each frame of the video, which picture it shows
const path = [];         // and where the page and the pointer were, to check the motion afterwards
const captions = [];     // [text, first frame fully shown, last frame fully shown]
const rests = [];        // [frame, share of the pointer drawn over words, those letters, the share allowed]
let still = 0;           // frames since the pointer or the page last moved
let most = REST_COVER;   // how much of a resting pointer may lie over words just now
const cuts = [];         // frames that open on another page, where the pointer starts afresh
let pictures = 0, last = "", wanted = null, pulse = null;

const END = `<span class="k">Who was early</span>
  <h1>search.lexthedev.com<em>/early</em></h1>
  <p>Solana tokens named on air, priced since. Built on <b>MarketBubbleSearch</b> for the Long Tail hackathon.</p>
  <p class="f">Price and onchain data powered by Coingecko API<br>${REPO}</p>`;

async function setStage(pad, where) {
  st.where = where;
  await page.evaluate(stage, {
    bar: BAR, pad, grow: 1.25, arrow: ARROW, hand: hand(), end: END,
    inter: readFileSync(join(ROOT, "demo/fonts/Inter-Variable.ttf")).toString("base64"),
    serif: readFileSync(join(ROOT, "demo/fonts/InstrumentSerif-Regular.ttf")).toString("base64"),
  });
}

const FADE_OUT = Math.round(FPS * 0.16), FADE_IN = Math.round(FPS * 0.24), RING = Math.round(FPS * 0.42);

async function tick() {
  if (wanted !== null && wanted !== st.cap) {
    if (st.capOpacity > 0) st.capOpacity = Math.max(0, +(st.capOpacity - 1 / FADE_OUT).toFixed(4));
    if (st.capOpacity === 0) { st.cap = wanted; wanted = null; }
  } else if (st.cap && st.capOpacity < 1) {
    st.capOpacity = Math.min(1, +(st.capOpacity + 1 / FADE_IN).toFixed(4));
  }
  if (pulse) { pulse.i++; st.ring = pulse.i > RING ? null : { x: pulse.x, y: pulse.y, p: pulse.i / RING }; if (!st.ring) pulse = null; }

  st.ms = order.length * 1000 / FPS;
  const was = path[path.length - 1];
  still = was && was[1] === +st.x.toFixed(2) && was[2] === +st.y.toFixed(2) && Math.abs(was[0] - st.scroll) < 0.01 ? still + 1 : 0;
  st.look = still === Math.round(REST * FPS);
  await page.mouse.move(st.x, st.y);
  const got = await page.evaluate(s => window.__demo(s), st);
  if (got.wrong.length) throw new Error(`frame ${order.length}: ${got.wrong.join("; ")}`);
  st.scroll = got.scroll;
  if (got.rest) rests.push([order.length, got.rest.share, got.rest.text, most]);
  const { data } = await cdp.send("Page.captureScreenshot", {
    format: "png", optimizeForSpeed: true, clip: { x: 0, y: got.scroll, width: W, height: H, scale: SCALE } });
  if (order.length === 0 && pngSize(data).join("x") !== `${W * SCALE}x${H * SCALE}`) throw new Error(`frames are ${pngSize(data).join("x")}`);
  if (data !== last) { writeFileSync(join(WORK, `${pictures++}.png`), Buffer.from(data, "base64")); last = data; }

  if (st.cap && st.capOpacity === 1 && (wanted === null || wanted === st.cap)) {
    const open = captions[captions.length - 1];
    if (open && open[0] === st.cap && open[2] === order.length - 1) open[2] = order.length;
    else captions.push([st.cap, order.length, order.length]);
  }
  order.push(pictures - 1);
  path.push([got.scroll, +st.x.toFixed(2), +st.y.toFixed(2)]);
}

const ease = p => (p < 0.5 ? 4 * p * p * p : 1 - Math.pow(-2 * p + 2, 3) / 2);
async function play(seconds, ...tracks) {
  const frames = Math.max(1, Math.round(seconds * FPS));
  for (let i = 1; i <= frames; i++) { for (const track of tracks) track(i / frames); await tick(); }
}
const hold = seconds => play(seconds);
const say = text => { wanted = text; };

// the pointer travels on a slight curve, never in a ruler line
function glide(x, y, shape = ease) {
  const x0 = st.x, y0 = st.y, dx = x - x0, dy = y - y0, far = Math.hypot(dx, dy) || 1;
  const bend = Math.min(36, far * 0.07), cx = (x0 + x) / 2 - dy / far * bend, cy = (y0 + y) / 2 + dx / far * bend;
  return p => { const t = shape(p), u = 1 - t; st.x = u * u * x0 + 2 * u * t * cx + t * t * x; st.y = u * u * y0 + 2 * u * t * cy + t * t * y; };
}
function scrolling(to) {
  const from = st.scroll;
  return p => { st.scroll = from + (to - from) * ease(p); };
}

// where something is on screen: a selector, or [selector, text it holds]
const find = (what, nth) => (Array.isArray(what) ? page.locator(what[0], { hasText: what[1] }) : page.locator(what)).nth(nth);
async function box(what, nth = 0) {
  const b = await find(what, nth).boundingBox();
  if (!b) throw new Error(`not on the page: ${what}`);
  return b;
}
// the box around its words alone, which is often much smaller than the room they are given
async function words(what, nth = 0) {
  const b = await find(what, nth).evaluate(el => {
    const r = document.createRange();
    r.selectNodeContents(el);
    const q = r.getBoundingClientRect();
    return q.width ? { x: q.x, y: q.y, width: q.width, height: q.height } : null;
  });
  if (!b) throw new Error(`no words on the page: ${what}`);
  return b;
}
function onScreen(what, x, y) {
  if (x < 4 || x > W - 4 || y < 4 || y > VIEW - 6) throw new Error(`${what} is off screen at ${Math.round(x)},${Math.round(y)}`);
  return [x, y];
}
async function point(what, fx = 0.5, fy = 0.5, nth = 0) {
  const b = await box(what, nth);
  return onScreen(what, b.x + b.width * fx, b.y + b.height * fy);
}
async function go([x, y], seconds = null) {
  const far = Math.hypot(x - st.x, y - st.y);
  await play(seconds ?? Math.min(1.15, Math.max(0.5, 0.38 + far / 1300)), glide(x, y));
}
const to = async (what, fx = 0.5, fy = 0.5, nth = 0, seconds = null) => go(await point(what, fx, fy, nth), seconds);
// The pointer points at words from beside them or from under them. It does
// not rest on them: the pointer is drawn down and to the right of its tip.
async function beside(what, nth = 0, seconds = null, fy = 0.5, gap = 9) {
  const b = await words(what, nth);
  await go(onScreen(what, b.x + b.width + gap, b.y + b.height * fy), seconds);
}
async function below(what, fx = 0.5, nth = 0, seconds = null, gap = 2) {
  const b = await words(what, nth);
  await go(onScreen(what, b.x + b.width * fx, b.y + b.height + gap), seconds);
}
// the space before a word in a link, where a fingertip hides no letter
async function gapBefore(what, word, nth = 0, seconds = null, fy = 0.4) {
  const at = await find(what, nth).evaluate((el, [word, fy]) => {
    const walk = document.createTreeWalker(el, NodeFilter.SHOW_TEXT), r = document.createRange();
    for (let node; (node = walk.nextNode());) {
      const i = node.data.indexOf(" " + word);
      if (i < 0) continue;
      r.setStart(node, i);
      r.setEnd(node, i + 1);
      const q = r.getBoundingClientRect();
      return [q.x + q.width / 2, q.y + q.height * fy];
    }
    return null;
  }, [word, fy]);
  if (!at) throw new Error(`"${word}" is not in ${what}`);
  await go(onScreen(what, at[0], at[1]), seconds);
}
// scroll until this sits `gap` pixels under the top of the screen
async function bring(what, gap = 20, seconds = 1.1, nth = 0) {
  const b = await box(what, nth);
  const most = await page.evaluate(() => document.documentElement.scrollHeight - innerHeight);
  const target = Math.max(0, Math.min(most, Math.round(st.scroll + b.y - gap)));
  if (Math.abs(target - st.scroll) > 1) await play(seconds, scrolling(target));
}
async function click() {
  await play(0.07, p => { st.press = 1 - 0.13 * p; });
  await page.mouse.down();
  await page.mouse.up();
  pulse = { x: st.x, y: st.y, i: 0 };
  await play(0.12, p => { st.press = 0.87 + 0.13 * p; });
}
async function type(text) {
  const beat = [0.11, 0.08, 0.13, 0.09, 0.1, 0.12];
  let i = 0;
  for (const letter of text) { await page.keyboard.type(letter); await hold(beat[i++ % beat.length]); }
}
async function fade(key, to, seconds) {
  const from = st[key];
  await play(seconds, p => { st[key] = +(from + (to - from) * p).toFixed(4); });
}
const PRESS = 0.76;   // how far down a button the fingertip goes: under its label, inside its edge
const scene = name => console.log(`${(order.length / FPS).toFixed(1).padStart(6)}s  ${name}`);

// ------------------------------------------------------------- the film

await page.goto(`${SITE}/early`, { waitUntil: "load" });
await page.waitForSelector(".tok");
// every chart comes in one request: have it in hand before the camera rolls
const n = await page.evaluate(async () => {
  const charts = await fetch("/v1/early/charts").then(r => r.json());
  CHARTS = charts.charts || {};   // eslint-disable-line no-undef
  const s = DATA.summary, c = DATA.checked;   // eslint-disable-line no-undef
  return { tokens: s.tokens, below: s.below, priced: s.priced, middle: Math.abs(s.median_now).toFixed(0),
           read: c.mentions_read, out: c.mentions_rejected, compared: c.second_source.compared,
           agree: c.second_source.agree, differ: c.second_source.differ };
});
if (n.differ.length !== 1) throw new Error(`the film is written for one token that differs, the board has ${n.differ.length}`);
const OPENED = "KLED", DIFFERS = n.differ[0];
await setStage(70, "search.lexthedev.com/early");

scene("the headline numbers");
st.cap = `Four crypto shows named <b>${n.tokens} Solana tokens</b> on air.`;
st.capOpacity = 1;
await hold(1.3);
await beside(".tally div:nth-child(1) b");
await hold(2.5);
say(`<b>${n.below} of the ${n.priced}</b> that still trade are below the price they were first named at.`);
await hold(2.6);
await beside(".tally div:nth-child(2) b");
await hold(2.4);

scene("the three finds");
say(`The middle one is down <b>${n.middle}%</b>. A few went the other way.`);
await bring("#finds", 250, 1.1);
await beside(".find-card .big", 0, null, 0.5, 12);
await hold(2.2);
await beside(".find-card .big", 1, 0.7, 0.5, 12);
await hold(1.3);

scene("the board");
say("Every row is the first time a show said a token's name, priced from then with the <b>Coingecko API</b>.");
await bring(".tools", 22, 1.25);
await beside(".head .first", 1);
await hold(2.1);
await beside(".head .n-then", 3, 0.8, 0.62);
await hold(2.6);

scene("sort and filter");
say("Sort by peak, best or worst. Filter by show.");
await to(".chip[data-sort=peak]", 0.5, PRESS);
await click();
await hold(1.9);
await to(".chip[data-pick=threadguy]", 0.5, PRESS);
await click();
await hold(2.1);
await to('.chip[data-pick=""]', 0.5, PRESS);
await click();
await hold(0.5);

scene("find one token");
say("Or type a ticker.");
await to("#find", 0.16, 0.5);
await click();
await hold(0.3);
await type(OPENED.toLowerCase());
await hold(0.9);
await beside(`#t-${OPENED} .head .first`);
await click();
await hold(0.5);

scene("its chart");
say("Each dashed line on the chart is a show's first mention.");
await bring(`#t-${OPENED}`, 10, 1.0);
await to(`#chart-${OPENED} svg`, 0.1, 0.62);
const [sweepX, sweepY] = await point(`#chart-${OPENED} svg`, 0.93, 0.5);
await play(4.4, glide(sweepX, sweepY, p => 0.5 - Math.cos(Math.PI * p) / 2));
await hold(1.1);

scene("what each show said");
say("Under it: each show's exact words, and the price then, 7 and 30 days later, at the peak and now.");
await bring(`#t-${OPENED} .mentions`, 40, 1.1);
await beside(`#t-${OPENED} .m .said`, 0, null, 0.5, 24);   // past the closing quote mark
await hold(2.4);
await to(`#t-${OPENED} .m .mnums`, 0.5, 1.12, 2, 0.9);
await hold(2.9);

scene("to the minute");
say("Shows that also aired on X are priced to the minute it was said.");
await beside(`#t-${OPENED} .m .t-minute`, 0, null, 0, 15);   // clear of the tag's own edge
await hold(4.0);

scene("the link to the second");
say("The link opens the recording at the second it was said.");
// a hand is taller than the room between two lines: on a link it may brush the line under it
most = 0.06;
await gapBefore(`#t-${OPENED} .m a.watch`, "at", 3, 0.6);
await hold(4.0);
most = REST_COVER;

scene("ready to share");
say("Every token has its own link and a post ready to send.");
await to(`#t-${OPENED} .acts .act`, 0.5, PRESS, 0);
await hold(2.1);
await to(`#t-${OPENED} .acts .act`, 0.5, PRESS, 1, 0.5);
await hold(1.9);

scene("the onchain facts");
say("Mint, first pool, liquidity and holders come from Coingecko's <b>Solana onchain data</b>.");
await bring(`#t-${OPENED}`, 10, 1.0);
await below([`#t-${OPENED} .facts span`, "first pool"]);
await hold(1.7);
await below([`#t-${OPENED} .facts span`, "holders"], 0.5, 0, 0.9);
await hold(2.6);

scene("the second price");
say(`Each change is worked out a second time from Coingecko's own coin price. <b>${n.agree} of ${n.compared}</b> agree.`);
await below([`#t-${OPENED} .facts span`, "by Coingecko"]);
await hold(6.2);

scene("the one that differs");
say("The one that differs says so on its row.");
await bring(".tools", 22, 0.9);
await to("#find", 0.3, 0.5);
await click();
await page.keyboard.press("Meta+A");
await hold(0.45);
await type(DIFFERS.toLowerCase());
await hold(0.8);
await beside(`#t-${DIFFERS} .head .first`);
await click();
await hold(0.4);
await below(`#t-${DIFFERS} .facts .differs`);
await hold(3.6);

scene("show by show");
say("Show by show: how many tokens each one named first, and what those did after.");
await bring(["h2", "Show by show"], 26, 1.2);
await to("#shows tbody tr", 0.2, 0.5, 0);
await hold(1.9);
await to("#shows tbody tr", 0.52, 0.5, 3, 1.0);
await hold(2.6);

scene("how a row gets here");
say("A ticker alone decides nothing, because copies share it.");
await bring(["h2", "How a row gets here"], 26, 1.1);
await to(".how div", 0.8, 0.84, 1);   // the room after its last line
await hold(3.2);
say(`<b>${n.read}</b> first mentions were read against the transcript. <b>${n.out}</b> were thrown out.`);
await below("#readcount");
await hold(5.0);

scene("the readme");
say("");
await fade("veil", 1, 0.3);
await page.goto(`https://${REPO}/blob/main/README.md`, { waitUntil: "load" });
const uses = ["article h3", "How Coingecko API is used"];
await page.locator(uses[0], { hasText: uses[1] }).waitFor();
st.scroll = 0; st.x = 1204; st.y = 330;   // in the margin beside the readme
cuts.push(order.length);
// the file list beside the readme is folded away, the readme is what is on show
const tree = page.locator('[data-testid="collapse-file-tree-button"]');
if (await tree.count()) { await tree.first().click(); await page.waitForTimeout(400); }
await page.mouse.move(st.x, st.y);
await setStage(0, REPO);
st.scroll = await page.evaluate(async top => { window.scrollTo(0, top); return window.scrollY; },
  Math.round((await box(uses)).y - 96));
say("The Coingecko API is the only source of prices and token data on the board.");
await fade("veil", 0, 0.35);
await hold(1.4);
await to(["article table", "/coins/list"], 0.3, 0.3);
await hold(3.6);
say("It runs from the repo with one command and no keys, and re-prices every morning.");
await bring(["article h3", "Run it"], 96, 1.6);
await to(["article pre", "serve_early.py"], 1.14, 0.62);   // just past the end of the command
await hold(4.6);

scene("the address");
say("");
await fade("veil", 1, 0.45);
await fade("end", 1, 0.5);
await hold(4.4);
scene("end");

await browser.close();

// ------------------------------------------------------------ the checks

writeFileSync(join(WORK, "order.json"), JSON.stringify({ fps: FPS, scale: SCALE, order, path }));
const seconds = order.length / FPS;
let slow = 0;
console.log("\ncaptions, seconds on screen and characters a second:");
for (const [text, from, until] of captions) {
  const plain = text.replace(/<[^>]+>/g, ""), up = (until - from + 1) / FPS, speed = plain.length / up;
  if (speed > READ_SPEED) slow++;
  console.log(`  ${up.toFixed(1).padStart(5)}s ${speed.toFixed(1).padStart(5)}  ${speed > READ_SPEED ? "TOO FAST  " : ""}${plain}`);
}
console.log("\nwhere the pointer rests, and how much of it lies over words:");
let onWords = 0;
for (const [frame, share, text, limit] of rests) {
  if (share > limit) onWords++;
  console.log(`  ${(frame / FPS).toFixed(1).padStart(6)}s ${(share * 100).toFixed(1).padStart(5)}%  ${share > limit ? "ON WORDS  " : ""}${text.slice(0, 48)}`);
}
let darts = 0;
for (let i = 1; i < path.length; i++) {
  const speed = Math.hypot(path[i][1] - path[i - 1][1], path[i][2] - path[i - 1][2]) * FPS;
  if (speed <= SWIFT || cuts.includes(i)) continue;
  if (!darts++) console.log("");
  console.log(`  the pointer darts at ${(i / FPS).toFixed(2)}s: ${Math.round(speed)} pixels a second`);
}
console.log(`\n${order.length} frames, ${pictures} different pictures, ${seconds.toFixed(1)}s`);
if (slow) throw new Error(`${slow} captions go by too fast to read`);
if (darts && !process.argv.includes("--loose")) throw new Error("the pointer moves too fast to follow");
if (onWords && !process.argv.includes("--loose")) throw new Error(`the pointer rests on words ${onWords} times`);
if (seconds > 175) throw new Error("the film runs past 2:55, the limit is three minutes");

// ------------------------------------------------------------- the print

async function print(file, height) {
  const scale = `scale=-2:${height}:flags=lanczos:in_range=pc:out_range=tv:out_color_matrix=bt709`;
  const ff = spawn("ffmpeg", ["-y", "-loglevel", "error", "-f", "image2pipe", "-framerate", String(FPS), "-c:v", "png", "-i", "-",
    "-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo", "-shortest",
    "-vf", `${scale},format=yuv420p`, "-c:v", "libx264", "-preset", "slow", "-crf", DRAFT ? "24" : "15",
    "-profile:v", "high", "-color_primaries", "bt709", "-color_trc", "bt709", "-colorspace", "bt709", "-color_range", "tv",
    "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", file], { stdio: ["pipe", "inherit", "inherit"] });
  const done = new Promise((ok, bad) => ff.on("close", code => (code ? bad(new Error(`ffmpeg stopped with ${code}`)) : ok())));
  let held = -1, bytes = null;
  for (const picture of order) {
    if (picture !== held) { bytes = readFileSync(join(WORK, `${picture}.png`)); held = picture; }
    if (!ff.stdin.write(bytes)) await new Promise(r => ff.stdin.once("drain", r));
  }
  ff.stdin.end();
  await done;
  console.log(`wrote ${file}`);
}
await print(OUT, H * SCALE);
if (!DRAFT) await print(OUT.replace(/\.mp4$/, "-1080p.mp4"), 1080);
