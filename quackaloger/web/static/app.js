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

  // ---- Live refresh when background work finishes ----------------------------
  // The job bar polls /activity/live. Each response carries the id of the newest
  // finished job; when it moves on, re-fetch this page and swap in every
  // [data-live] region, so scans and lookups show up without a manual reload.
  // Regions the user is working in (focused, ticked rows, edited fields) are kept.
  var lastDone = null;

  function busy(el) {
    if (el.contains(document.activeElement) && document.activeElement !== document.body) return true;
    if (el.querySelector("input[name=item_ids]:checked")) return true;
    var fields = el.querySelectorAll("input:not([type=hidden]):not([type=checkbox]):not([type=radio]), textarea");
    for (var i = 0; i < fields.length; i++) {
      if (fields[i].value !== fields[i].defaultValue) return true;
    }
    return false;
  }

  function refreshLive() {
    fetch(window.location.href, { headers: { "Accept": "text/html" }, credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (html) {
        if (!html) return;
        var doc = new DOMParser().parseFromString(html, "text/html");
        document.querySelectorAll("[data-live][id]").forEach(function (el) {
          var fresh = doc.getElementById(el.id);
          if (!fresh || busy(el)) return;
          el.replaceWith(fresh);
          if (window.htmx) window.htmx.process(fresh);
        });
        updateBulk();
      })
      .catch(function () {});
  }
  window.quackRefreshLive = refreshLive;

  function jobState() {
    var bar = document.getElementById("jobbar");
    return bar ? parseInt(bar.dataset.lastJobDone || "0", 10) : null;
  }
  document.addEventListener("DOMContentLoaded", function () { lastDone = jobState(); });
  // The job bar replaces itself on every poll (outerHTML), so check after settle.
  document.addEventListener("htmx:afterSettle", function () {
    var done = jobState();
    if (done === null) return;
    if (lastDone !== null && done > lastDone) refreshLive();
    lastDone = done;
  });

  // ---- Modal ---------------------------------------------------------------
  // Anything loaded into #modal-body (hx-target="#modal-body") opens the dialog.
  document.addEventListener("htmx:afterSwap", function (e) {
    if (e.target && e.target.id === "modal-body") {
      var m = document.getElementById("modal");
      if (m && !m.open) m.showModal();
    }
  });
  document.addEventListener("click", function (e) {
    var m = document.getElementById("modal");
    if (!m || !m.open) return;
    if (e.target.closest("[data-close-modal]") || e.target === m) m.close();
  });

  // Keyboard: "/" focuses search.
  document.addEventListener("keydown", function (e) {
    if (e.key === "/" && !/input|textarea|select/i.test(document.activeElement.tagName)) {
      var s = document.querySelector("[data-search]");
      if (s) { e.preventDefault(); s.focus(); }
    }
  });
})();
