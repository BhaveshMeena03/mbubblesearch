/* What the pages that search somebody's posts do: posts.html (Ansem) and
 * elon-posts.html (Elon Musk). The page says whose they are on <body>:
 *
 *   data-api="/v1/posts"    where its posts are asked for
 *   data-path="/posts"      the page, and what a post's own link sits under
 *   data-handle="blknoiz06" his handle, in lower case
 */
"use strict";
var API = "";
var HOME = document.body.dataset.path, POSTS = API + document.body.dataset.api;
var BUSY = false, ASKED = "";

function $(id){ return document.getElementById(id); }
function esc(s){ return String(s == null ? "" : s)
  .replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;")
  .replace(/"/g,"&quot;").replace(/'/g,"&#39;"); }

/* Only ever a link to a post on x.com. Anything else from the data is not
   somewhere a visitor is sent. */
function postUrl(u){
  try{ var p = new URL(u);
       return (p.protocol === "https:" && p.hostname === "x.com" &&
               /^\/[A-Za-z0-9_]{1,15}\/status\/\d+$/.test(p.pathname)) ? p.href : "";
  }catch(e){ return ""; }
}
var MONTHS = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
function dated(iso){
  var p = String(iso || "").slice(0, 10).split("-"), m = MONTHS[+p[1] - 1];
  return p.length === 3 && m ? {d: String(+p[2]), m: m, y: p[0]} : null;
}
function day(iso){
  var t = dated(iso);
  return t ? t.m + " " + t.d + ", " + t.y : "";
}

/* What a reply or a quote is called beside its date. The handle he was
   answering is there when it is on file. */
function kind(p){
  if (p.kind === "quote") return "above a post he quoted";
  if (p.kind !== "reply") return "";
  if (!p.to) return "a reply";
  return String(p.to).toLowerCase() === document.body.dataset.handle
    ? "in a thread of his own" : "a reply to @" + p.to;
}

function card(p){
  var href = postUrl(p.url), what = kind(p);
  return "<article class='post'>" +
    "<div class='meta'><b>" + esc(day(p.date)) + "</b>" +
      (what ? "<span class='tag'>" + esc(what) + "</span>" : "") +
      (href ? "<a class='open' href='" + esc(href) + "' target='_blank' rel='noopener'>open on X &rarr;</a>" : "") +
    "</div>" +
    "<p class='words'>" + esc(p.text) + "</p>" +
    "</article>";
}

function side(p){
  var href = postUrl(p.url), t = dated(p.date);
  if (!href || !t) return "";
  return "<a class='side' href='" + esc(href) + "' target='_blank' rel='noopener'>" +
    "<span class='when'><b>" + esc(t.d) + "</b><span>" + esc(t.m + " " + t.y) + "</span></span>" +
    "<span class='t'>" + esc(p.text) + "</span></a>";
}

function covers(c){
  if (!c || !c.count || !c.first || !c.last) return;
  $("s-count").textContent = Number(c.count).toLocaleString("en-US");
  $("s-replies").textContent = Number((c.kinds || {}).reply || 0).toLocaleString("en-US");
  $("s-first").textContent = day(c.first);
  $("s-last").textContent = day(c.last);
}

function list(title, posts){
  $("from").textContent = title;
  $("posts").innerHTML = posts.map(card).join("");
  $("hits").hidden = !posts.length;
}

/* The answer panel: still reading, or `html` and the posts under it. */
function show(html, posts, reading){
  document.body.classList.add("asked");
  $("answer").classList.add("on");
  $("reading").hidden = !reading;
  $("answer-head").hidden = !!reading;
  $("said").innerHTML = html;
  $("share").hidden = true;
  list("The posts this was written from", posts);
}

// The answer being typed now (/demo/typer.js), so a newer question can
// stop it.
var TYPING = null;
function stopTyping(){
  if (TYPING) { TYPING.stop(); TYPING = null; }
  $("said").classList.remove("typing");
}

// Paragraphs, each escaped: the answer is his posts quoted, never markup.
function paragraphs(text){
  return String(text || "").split(/\n{2,}/).filter(function(x){ return x.trim(); })
    .map(function(x){ return "<p>" + esc(x.trim()) + "</p>"; }).join("");
}

/* The answer opens under the question. On a phone that is off the bottom
   of the screen, and nav.js brings it up. In a short window it is done
   here. */
function bringUp(){
  var a = $("answer"), calm = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (window.revealOnPhone && window.revealOnPhone(a)) return;
  if (a.getBoundingClientRect().top > window.innerHeight * .72)
    a.scrollIntoView({behavior: calm ? "auto" : "smooth", block: "start"});
}

function ask(question){
  question = String(question || "").trim();
  if (!question || BUSY) return;
  stopTyping();
  BUSY = true; ASKED = question;
  $("go").disabled = true;
  $("q").value = question;
  // So the address can be copied as it stands. Not a step to go Back through.
  try { history.replaceState(null, "", HOME + "?q=" + encodeURIComponent(question)); } catch (e) {}
  show("", [], true);
  bringUp();
  fetch(POSTS + "/search", {
    method: "POST", headers: {"content-type": "application/json"},
    body: JSON.stringify({query: question})
  }).then(function(r){
    if (r.status === 429) throw new Error("busy");
    if (!r.ok) throw new Error("down");
    return r.json();
  }).then(function(d){
    // It arrives whole, checked against the posts before it is sent, and
    // is typed out at the Market Bubble page's pace rather than landing
    // as a block.
    show("", Array.isArray(d.posts) ? d.posts : []);
    bringUp();
    covers(d.coverage);
    var said = $("said");
    said.classList.add("typing");
    TYPING = Typer(function(text){ said.innerHTML = paragraphs(text); });
    TYPING.push(String(d.answer || ""));
    TYPING.finish(function(){ said.classList.remove("typing"); $("share").hidden = false; });
  }).catch(function(e){
    stopTyping();
    show("<p>" + (e.message === "busy"
      ? "Too many questions right now. Try again in a minute."
      : "That did not go through. Try again in a minute.") + "</p>", []);
  }).then(function(){
    BUSY = false;
    $("go").disabled = false;
  });
}

$("f").addEventListener("submit", function(e){
  e.preventDefault(); ask($("q").value);
});
$("tries").addEventListener("click", function(e){
  var b = e.target.closest(".try"); if (b) ask(b.textContent);
});
$("share").addEventListener("click", function(){
  var url = location.origin + HOME + "?q=" + encodeURIComponent(ASKED), b = this;
  (navigator.clipboard ? navigator.clipboard.writeText(url) : Promise.reject())
    .then(function(){ b.textContent = "copied \u2713"; })
    .catch(function(){ prompt("Copy this link:", url); });
  setTimeout(function(){ b.textContent = "share link"; }, 2000);
});

fetch(POSTS + "/archive").then(function(r){ return r.ok ? r.json() : null; })
  .then(covers).catch(function(){});
fetch(POSTS + "/shown").then(function(r){ return r.ok ? r.json() : null; })
  .then(function(d){
    var rows = ((d && d.posts) || []).map(side).join("");
    $("side").innerHTML = rows;
    $("beside").hidden = !rows;
  }).catch(function(){});

/* The address of one post. It is on its way to X (app/posts.py,
   render_page), and this is what is behind it for anybody who is not. */
function open1(id){
  fetch(POSTS + "/" + id).then(function(r){ return r.ok ? r.json() : null; })
    .then(function(p){
      // A question asked meanwhile has the page.
      if (!p || BUSY || $("answer").classList.contains("on")) return;
      list("The post that was quoted", [p]);
    }).catch(function(){});
}

/* A shared link can carry its question. */
var shared = new URLSearchParams(location.search).get("q");
var one = location.pathname.indexOf(HOME + "/") === 0
  && /^(\d{5,25})\/?$/.exec(location.pathname.slice(HOME.length + 1));
if (shared) ask(shared.slice(0, 300));
else if (one) open1(one[1]);
