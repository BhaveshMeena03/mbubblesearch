/* Play a moment where it is cited, and answer a question on the page.
 *
 * An episode page lists what was covered beside the time it was said.
 * Each time used to be a link out to the broadcast on X, and X opens a
 * broadcast at a second only for somebody logged in on a desktop: on a
 * phone, in the app or logged out, the link started the show from the
 * beginning. So a time whose moment is on YouTube is played here, under
 * the line it belongs to, in the one player that can be put in a page and
 * started at a second.
 *
 * The page is whole without this file. Each time is an ordinary link to
 * the same second on YouTube; this only keeps the reader on the page. A
 * time with no YouTube copy carries no data-yt, and stays a link to X.
 *
 * The box asks this one recording (/v1/episodes/<id>/ask). Without this
 * file it is a form that takes the question to /home, which asks them all.
 */
(function () {
  "use strict";

  var ID = /^[A-Za-z0-9_-]{11}$/;
  var open = null;                    // the time being played, and its player

  function shut() {
    if (!open) return;
    open.box.remove();
    open.link.classList.remove("on");
    open.link.setAttribute("aria-expanded", "false");
    open = null;
  }

  function player(link, video, at) {
    var box = document.createElement("div");
    box.className = "player";

    var frame = document.createElement("iframe");
    // No cookies until it is played, and nothing suggested afterwards
    // but the same channel: this is a citation, not a way into YouTube.
    frame.src = "https://www.youtube-nocookie.com/embed/" + video
      + "?start=" + at + "&autoplay=1&rel=0&modestbranding=1&playsinline=1";
    frame.title = "The recording, from " + link.textContent;
    frame.setAttribute("allow", "autoplay; encrypted-media; fullscreen; picture-in-picture");
    frame.setAttribute("allowfullscreen", "");
    box.appendChild(frame);

    var bar = document.createElement("p");
    bar.className = "player-bar";
    var out = document.createElement("a");
    out.href = link.href;
    out.target = "_blank";
    out.rel = "noopener";
    out.textContent = "Open on YouTube";
    var close = document.createElement("button");
    close.type = "button";
    close.textContent = "Close";
    close.addEventListener("click", function () {
      var back = open && open.link;
      shut();
      if (back) back.focus();
    });
    bar.appendChild(out);
    bar.appendChild(close);
    box.appendChild(bar);
    return box;
  }

  document.addEventListener("click", function (event) {
    var link = event.target.closest ? event.target.closest("a.at[data-yt]") : null;
    if (!link) return;
    // A click that asks for a new tab or a new window gets one.
    if (event.defaultPrevented || event.button !== 0 || event.metaKey
        || event.ctrlKey || event.shiftKey || event.altKey) return;
    var video = link.getAttribute("data-yt");
    var at = parseInt(link.getAttribute("data-at"), 10);
    var row = link.closest(".topic");
    if (!ID.test(video || "") || !(at >= 0) || !row) return;   // leave it a link
    event.preventDefault();

    // The time that is playing, pressed again, closes it.
    var same = open && open.link === link;
    shut();
    if (same) return;

    var box = player(link, video, at);
    row.parentNode.insertBefore(box, row.nextSibling);
    link.classList.add("on");
    link.setAttribute("aria-expanded", "true");
    open = { link: link, box: box };

    // On a small screen the player can land below the fold.
    var edge = box.getBoundingClientRect();
    if (edge.bottom > window.innerHeight || edge.top < 0) {
      box.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  });

  document.addEventListener("keydown", function (event) {
    if (event.key === "Escape" && open) {
      var back = open.link;
      shut();
      back.focus();
    }
  });

  // --- asking the episode ------------------------------------------------

  var form = document.getElementById("ask");
  if (!form || !window.Cite || !window.Typer || !window.AbortController) return;

  var box = document.getElementById("ask-q");
  var button = form.querySelector("button");
  var chips = document.getElementById("asks");
  var out = document.getElementById("ask-out");
  var state = document.getElementById("ask-state");
  var answer = document.getElementById("ask-answer");
  var stage = document.getElementById("ask-player");
  var all = document.getElementById("ask-all");
  var busy = false;

  // Being refused for asking too fast and there being no answer are not
  // the same thing and must not read the same.
  var TROUBLE = {
    429: "That is a lot of questions at once. Give it a minute and ask again.",
    503: "The archive is reloading. Try again in a moment."
  };

  // A cited time: played here when the recording is on YouTube, opened
  // on X when it is not.
  function play(cite) {
    var from = cite.hit.yt;
    var links = answer.querySelectorAll(".cite");
    var link = null;
    for (var i = 0; i < links.length; i++) {
      if (links[i].textContent === cite.stamp) { link = links[i]; break; }
    }
    if (!link || !from || !ID.test(from[0])) {
      window.open(cite.href, "_blank", "noopener");
      return;
    }
    var at = Math.max(0, from[1] + cite.sec - Math.floor(Number(cite.hit.start_seconds)));
    shut();
    var made = player(link, from[0], at);
    made.querySelector("a").href = "https://www.youtube.com/watch?v=" + from[0] + "&t=" + at + "s";
    stage.appendChild(made);
    link.classList.add("on");
    open = { link: link, box: made };
    var edge = made.getBoundingClientRect();
    if (edge.bottom > window.innerHeight || edge.top < 0) {
      made.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }
  }

  function ask(question) {
    question = question.trim();
    if (busy || !question) return;
    busy = true;
    button.disabled = true;
    shut();
    out.hidden = false;
    state.textContent = "Searching this episode";
    answer.textContent = "";
    all.href = "/home?q=" + encodeURIComponent(question);

    var stop = new AbortController();
    var bell = setTimeout(function () { stop.abort(); }, 45000);
    var hits = [], said = "", refused = "";
    var typer = window.Typer(function (text) { window.Cite.paint(answer, text, hits, play); });

    window.Cite.stream("/v1/episodes/" + form.getAttribute("data-id") + "/ask",
      { query: question }, stop.signal, function (event, data) {
        if (event === "hits") {
          hits = Array.isArray(data) ? data : [];
        } else if (event === "refusal") {
          refused = (data && data.text) || "";
        } else if (event === "error") {
          throw new Error("stream failed");
        } else if (event === "message" && data && typeof data.text === "string") {
          if (!said) { state.textContent = ""; answer.classList.add("typing"); }
          said += data.text;
          typer.push(data.text);
        }
      })
      .then(function () {
        return new Promise(function (resolve) { typer.finish(resolve); });
      })
      .then(function () {
        state.textContent = "";
        // The stock line names the archive. Here only one recording of it
        // was asked, and the link under this asks the rest.
        if (!said || /^I couldn.t find that in the archive\.?$/.test(said.trim())) {
          said = "Nothing in this episode is about that.";
        }
        window.Cite.paint(answer, refused || said, hits, play, true);
      })
      .catch(function (err) {
        typer.stop();
        if (said) {
          window.Cite.paint(answer, said, hits, play, true);
          state.textContent = "The answer was cut short.";
          return;
        }
        state.textContent = err && err.name === "AbortError"
          ? "That took too long to come back. Try again."
          : TROUBLE[err && err.status] || "Something went wrong. Try again.";
      })
      .then(function () {
        clearTimeout(bell);
        answer.classList.remove("typing");
        busy = false;
        button.disabled = false;
      });
  }

  form.addEventListener("submit", function (event) {
    event.preventDefault();
    ask(box.value);
  });
  if (chips) chips.addEventListener("submit", function (event) { event.preventDefault(); });
  if (chips) chips.addEventListener("click", function (event) {
    var chip = event.target.closest ? event.target.closest("button") : null;
    if (!chip) return;
    event.preventDefault();
    box.value = chip.value;
    ask(chip.value);
  });
})();
