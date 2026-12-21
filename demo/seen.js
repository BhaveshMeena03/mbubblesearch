/* Tells the site that a person is on this page, once.
 *
 * The visitor count could not tell a reader from a crawler that calls
 * itself Chrome, and most page views are the second kind. A crawler loads
 * the page and leaves; a person scrolls it, taps it, types in it or moves
 * the pointer. The first time that happens this sends the page's own path,
 * and nothing else: no question, no cookie, nothing that says who it is.
 */
(function () {
  "use strict";
  if (!navigator.sendBeacon || navigator.webdriver) return;

  var SIGNS = ["pointermove", "pointerdown", "touchstart", "keydown", "wheel"];

  function told(event) {
    // Only what a hand did. A script can fire these too.
    if (!event.isTrusted) return;
    SIGNS.forEach(function (sign) { window.removeEventListener(sign, told); });
    navigator.sendBeacon("/v1/seen", location.pathname);
  }

  SIGNS.forEach(function (sign) {
    window.addEventListener(sign, told, { passive: true });
  });
})();
