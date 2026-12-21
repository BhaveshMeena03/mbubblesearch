/* Narrows the list on /first as you type.
 *
 * Every row carries the names people use for its subject, so "wif" and
 * "dogwifhat" find the same one. The list is whole without this file, and
 * the box is only shown once it can do something.
 */
(function () {
  "use strict";

  var box = document.getElementById("find-q");
  var none = document.getElementById("none");
  var ask = document.getElementById("none-ask");
  var rows = Array.prototype.slice.call(document.querySelectorAll(".row[data-name]"));
  var sections = Array.prototype.slice.call(document.querySelectorAll("section"));
  if (!box || !rows.length) return;

  function narrow() {
    var want = box.value.toLowerCase().replace(/^\$/, "").replace(/\s+/g, " ").trim();
    var shown = 0;
    rows.forEach(function (row) {
      var hit = !want || row.getAttribute("data-name").indexOf(want) > -1;
      row.hidden = !hit;
      if (hit) shown++;
    });
    sections.forEach(function (section) {
      section.hidden = !section.querySelector(".row:not([hidden])");
    });
    none.hidden = shown > 0;
    ask.href = "/home?q=" + encodeURIComponent("What was said about " + box.value.trim() + "?");
  }

  box.addEventListener("input", narrow);
  box.addEventListener("keydown", function (event) {
    if (event.key !== "Enter") return;
    var left = rows.filter(function (row) { return !row.hidden; });
    if (box.value.trim() && left.length === 1) location.href = left[0].href;
  });
  document.getElementById("find").hidden = false;
  if (box.value) narrow();            // the browser kept it from last time
})();
