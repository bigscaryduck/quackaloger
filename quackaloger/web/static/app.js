// Quackaloger UI helpers. HTMX does the heavy lifting; this file only covers
// toasts, the folder picker, and list selection.
(function () {
  "use strict";

  function toast(message, kind) {
    var box = document.getElementById("toasts");
    if (!box) return;
    var el = document.createElement("div");
    el.className = "toast toast-" + (kind || "ok");
    el.textContent = message;
    box.appendChild(el);
    setTimeout(function () { el.classList.add("leaving"); }, 4200);
    setTimeout(function () { el.remove(); }, 4700);
  }
  window.quackToast = toast;

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll("#toasts .toast").forEach(function (el) {
      setTimeout(function () { el.classList.add("leaving"); }, 4200);
      setTimeout(function () { el.remove(); }, 4700);
    });
    updateBulk();
  });

  document.body && document.body.addEventListener("toast", function (e) {
    toast(e.detail.message, e.detail.kind);
  });
  document.addEventListener("toast", function (e) { toast(e.detail.message, e.detail.kind); });

  // After a row is approved/ignored via HTMX it is removed; refresh counts.
  document.addEventListener("htmx:afterSwap", function () { updateBulk(); });

  // ---- Folder picker -----------------------------------------------------
  document.addEventListener("click", function (e) {
    var pick = e.target.closest("[data-pick-folder]");
    if (pick) {
      e.preventDefault();
      var input = document.getElementById(pick.dataset.target);
      if (input) {
        input.value = pick.dataset.pickFolder;
        input.dispatchEvent(new Event("change", { bubbles: true }));
      }
      var panel = pick.closest(".picker");
      if (panel) panel.innerHTML = "";
    }
    var close = e.target.closest("[data-close-picker]");
    if (close) {
      e.preventDefault();
      close.closest(".picker").innerHTML = "";
    }
  });

  // ---- List selection / bulk bar ----------------------------------------------
  function updateBulk() {
    var boxes = document.querySelectorAll("input[name=item_ids]");
    var checked = document.querySelectorAll("input[name=item_ids]:checked");
    var bar = document.getElementById("bulkbar");
    if (bar) {
      bar.classList.toggle("active", checked.length > 0);
      var count = bar.querySelector("[data-count]");
      if (count) count.textContent = checked.length;
    }
    var all = document.getElementById("select-all");
    if (all) {
      all.checked = boxes.length > 0 && checked.length === boxes.length;
      all.indeterminate = checked.length > 0 && checked.length < boxes.length;
    }
  }
  document.addEventListener("change", function (e) {
    if (e.target.id === "select-all") {
      document.querySelectorAll("input[name=item_ids]").forEach(function (b) { b.checked = e.target.checked; });
    }
    if (e.target.name === "item_ids" || e.target.id === "select-all") updateBulk();
  });

  // Keyboard: "/" focuses search.
  document.addEventListener("keydown", function (e) {
    if (e.key === "/" && !/input|textarea|select/i.test(document.activeElement.tagName)) {
      var s = document.querySelector("[data-search]");
      if (s) { e.preventDefault(); s.focus(); }
    }
  });
})();
