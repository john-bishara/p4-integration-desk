/* Progressive enhancement only, served from /static so the pages work under a strict Content-Security-Policy
   (script-src 'self', no inline script or on* attributes). Without JavaScript the forms work the same. */
/* A submit button with data-pending says what is happening and cannot be pressed twice. */
document.addEventListener("submit", function (e) {
  var b = e.submitter || e.target.querySelector("button[data-pending]");
  if (!b || !b.dataset.pending || e.defaultPrevented) return;
  var t = b.querySelector(".fname") || b;  /* break-it cards keep their description */
  b.dataset.label = t.textContent;
  t.textContent = b.dataset.pending;
  b.setAttribute("aria-busy", "true");
  e.target.setAttribute("aria-busy", "true");
  setTimeout(function () { b.disabled = true; }, 0);
});
window.addEventListener("pageshow", function (e) {
  if (!e.persisted) return;
  document.querySelectorAll("button[aria-busy]").forEach(function (b) {
    var t = b.querySelector(".fname") || b;
    t.textContent = b.dataset.label || t.textContent; b.disabled = false; b.removeAttribute("aria-busy");
    if (b.form) b.form.removeAttribute("aria-busy");
  });
});
/* Filters with data-autosubmit apply as soon as they change (they used to carry an inline onchange). */
document.addEventListener("change", function (e) {
  var el = e.target;
  if (el && el.form && el.hasAttribute("data-autosubmit")) el.form.submit();
});
