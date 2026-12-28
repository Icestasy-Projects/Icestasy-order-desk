/* Icestasy Order Desk · interface layer
   Presentation only: theme wipe, toasts, confirm dialog, odometer, text decode,
   drag-lift, avatar fan, swipe tray, depth carousel, collapse, check-draw.
   Nothing in here talks to the API or changes what any action does. */
(function () {
  "use strict";
  var root = document.documentElement;
  var reduced = function () { return window.matchMedia("(prefers-reduced-motion: reduce)").matches; };
  var esc = function (s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]; }); };
  var UI = (window.UI = window.UI || {});

  /* Pack formats are always listed in this order: 4L, 12 cups, 500ml, 150ml,
     then anything else alphabetically. */
  var PACK_ORDER = ["4L Bulk", "12 Cups", "500ml", "150ml"];
  UI.comparePackFormats = function (a, b) {
    var ia = PACK_ORDER.indexOf(a), ib = PACK_ORDER.indexOf(b);
    ia = ia === -1 ? PACK_ORDER.length : ia;
    ib = ib === -1 ? PACK_ORDER.length : ib;
    return ia - ib || String(a).localeCompare(String(b));
  };

  /* ── Collapsible side navigation (desktop) ─────────────────────────── */
  try { if (localStorage.getItem("icestasy_nav") === "collapsed") root.classList.add("nav-collapsed"); } catch (_) {}
  // The logo at the top of the side menu is the collapse / expand button (no separate button).
  function initNavToggle() {
    var bar = document.querySelector(".tab-bar");
    var logo = bar && bar.querySelector(".side-brand");
    if (!logo || logo.dataset.navToggle) return;
    logo.dataset.navToggle = "1";
    bar.querySelectorAll(".tab-btn").forEach(function (b) { b.title = b.textContent.replace(/\s+/g, " ").trim(); });
    logo.setAttribute("role", "button");
    logo.setAttribute("tabindex", "0");
    function sync() {
      var c = root.classList.contains("nav-collapsed");
      logo.setAttribute("aria-label", c ? "Expand the menu" : "Collapse the menu");
      logo.title = c ? "Expand the menu" : "Collapse the menu";
      logo.setAttribute("aria-expanded", c ? "false" : "true");
    }
    function toggle(e) {
      e.preventDefault();
      var c = root.classList.toggle("nav-collapsed");
      try { localStorage.setItem("icestasy_nav", c ? "collapsed" : "open"); } catch (_) {}
      sync();
    }
    logo.addEventListener("click", toggle);
    logo.addEventListener("keydown", function (e) { if (e.key === "Enter" || e.key === " ") toggle(e); });
    sync();
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initNavToggle); else initNavToggle();

  /* ── Theme + circular wipe ─────────────────────────────────────────── */
  UI.theme = function () { return root.getAttribute("data-theme") === "dark" ? "dark" : "light"; };
  function applyTheme(t) {
    root.setAttribute("data-theme", t);
    try { localStorage.setItem("icestasy_theme", t); } catch (_) {}
    var m = document.querySelector('meta[name="theme-color"]');
    if (m) m.setAttribute("content", t === "dark" ? "#170F1A" : "#4F1964");
  }
  UI.toggleTheme = function (ev) {
    var next = UI.theme() === "dark" ? "light" : "dark";
    var el = ev && (ev.currentTarget || ev.target);
    var r = el && el.getBoundingClientRect ? el.getBoundingClientRect() : { left: innerWidth - 40, top: 30, width: 0, height: 0 };
    var x = r.left + r.width / 2, y = r.top + r.height / 2;
    var rad = Math.hypot(Math.max(x, innerWidth - x), Math.max(y, innerHeight - y));
    root.style.setProperty("--wx", x + "px");
    root.style.setProperty("--wy", y + "px");
    root.style.setProperty("--wr", rad + "px");
    if (reduced()) { applyTheme(next); return; }
    if (document.startViewTransition) {
      document.startViewTransition(function () { applyTheme(next); });
      return;
    }
    // Browsers without View Transitions: grow a disc in the incoming background colour, then swap.
    var disc = document.createElement("div");
    disc.className = "wipe-fallback";
    disc.style.background = next === "dark" ? "#170F1A" : "#FAF6F7";
    document.body.appendChild(disc);
    disc.addEventListener("animationend", function () { applyTheme(next); disc.remove(); });
  };
  window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function (e) {
    try { if (localStorage.getItem("icestasy_theme")) return; } catch (_) {}
    applyTheme(e.matches ? "dark" : "light");
  });

  /* ── Check-draw mark ───────────────────────────────────────────────── */
  UI.checkSvg = function (cls) {
    return '<svg class="check-draw ' + (cls || "") + '" viewBox="0 0 60 60" aria-hidden="true"><circle cx="30" cy="30" r="28"/><path d="M18 31.5 26.5 40 43 22"/></svg>';
  };

  /* ── Toast stack ───────────────────────────────────────────────────── */
  var toastBox = null, toasts = [];
  function layoutToasts() {
    toasts.forEach(function (t, idx) {
      var i = toasts.length - 1 - idx;
      t.el.style.setProperty("--i", i);
      t.el.style.zIndex = 100 - i;
      t.el.style.visibility = i > 4 ? "hidden" : "visible";
    });
  }
  function dismissToast(t) {
    if (t.gone) return; t.gone = true; clearTimeout(t.timer);
    t.el.classList.add("leaving");
    toasts = toasts.filter(function (x) { return x !== t; });
    layoutToasts();
    setTimeout(function () { t.el.remove(); }, 380);
  }
  var ICONS = {
    success: '<svg class="toast-ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="m7.5 12.5 3 3 6-7"/></svg>',
    error: '<svg class="toast-ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="M12 7.5v5.5M12 16.5v.01"/></svg>',
    info: '<svg class="toast-ic" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="M12 11v5.5M12 7.5v.01"/></svg>',
  };
  UI.toast = function (message, opts) {
    opts = opts || {};
    var text = String(message == null ? "" : message);
    var type = opts.type || (/could not|couldn't|failed|error|cannot|can't|unable|invalid|not allowed/i.test(text) ? "error"
      : /ready|reset|deleted|saved|added|moved|created|updated|approved|success|copied/i.test(text) ? "success" : "info");
    var lines = text.split("\n");
    var title = opts.title || (lines.length > 1 ? lines[0] : "");
    var body = opts.title ? text : (lines.length > 1 ? lines.slice(1).join("\n").trim() : text);
    var secret = /one-time password:\s*(\S+)/i.exec(text);
    var sticky = opts.sticky != null ? opts.sticky : !!secret;
    var dur = opts.duration || (type === "error" ? 6500 : 4200);

    if (!toastBox) {
      toastBox = document.createElement("div");
      toastBox.className = "toasts"; toastBox.setAttribute("role", "region"); toastBox.setAttribute("aria-label", "Notifications");
      toastBox.setAttribute("aria-live", "polite");
      document.body.appendChild(toastBox);
    }
    var el = document.createElement("div");
    el.className = "toast " + type;
    el.setAttribute("role", type === "error" ? "alert" : "status");
    el.innerHTML = ICONS[type] +
      '<div class="toast-body">' + (title ? "<b>" + esc(title) + "</b>" : "") + esc(body) + "</div>" +
      (secret ? '<button class="toast-act" type="button">Copy password</button>' : "") +
      '<button class="toast-x" type="button" aria-label="Dismiss">Close</button>' +
      (sticky ? "" : '<span class="toast-bar" style="--dur:' + dur + 'ms"></span>');
    toastBox.appendChild(el);
    var t = { el: el, gone: false, timer: null };
    toasts.push(t);
    if (toasts.length > 6) dismissToast(toasts[0]);
    layoutToasts();
    el.querySelector(".toast-x").onclick = function () { dismissToast(t); };
    if (secret) {
      el.querySelector(".toast-act").onclick = function (e) {
        var b = e.currentTarget;
        (navigator.clipboard ? navigator.clipboard.writeText(secret[1]) : Promise.reject()).then(function () { b.textContent = "Copied"; }, function () { b.textContent = "Select and copy"; });
      };
    }
    if (!sticky) {
      var arm = function () { t.timer = setTimeout(function () { dismissToast(t); }, dur); };
      arm();
      el.addEventListener("mouseenter", function () { clearTimeout(t.timer); var b = el.querySelector(".toast-bar"); if (b) b.style.animationPlayState = "paused"; });
      el.addEventListener("mouseleave", function () { var b = el.querySelector(".toast-bar"); if (b) b.style.animationPlayState = "running"; arm(); });
    }
    return t;
  };
  // Replace blocking browser alerts with the stack.
  window.alert = function (msg) { UI.toast(msg); };

  /* ── Confirm dialog (promise based) ────────────────────────────────── */
  UI.confirm = function (message, opts) {
    opts = opts || {};
    var msg = String(message || "");
    var danger = opts.danger != null ? opts.danger : /delete|remove|reject|deactivate|discontinue|cannot be undone|permanently/i.test(msg);
    var verb = opts.okLabel || (/^permanently delete/i.test(msg) ? "Delete permanently" : (/^(delete|remove|reject|deactivate|discontinue|reset|move|release|put)/i.exec(msg) || [])[0] || "Confirm");
    verb = verb.charAt(0).toUpperCase() + verb.slice(1).toLowerCase();
    if (/^put$/i.test(verb)) verb = "Put on hold";
    var first = msg.split(/\n\n/)[0];
    var rest = msg.split(/\n\n/).slice(1).join("\n\n");
    var title = opts.title || (danger ? "Please confirm" : "Before you continue");
    return new Promise(function (resolve) {
      var prev = document.activeElement;
      var wrap = document.createElement("div");
      wrap.className = "ui-confirm"; wrap.setAttribute("role", "alertdialog"); wrap.setAttribute("aria-modal", "true");
      wrap.innerHTML = '<div class="ui-confirm-card"><h3>' + esc(title) + "</h3><p>" + esc(first) + (rest ? "\n\n" + esc(rest) : "") + '</p>' +
        '<div class="ui-confirm-actions"><button type="button" class="btn-option" data-r="0">Cancel</button>' +
        '<button type="button" class="btn-primary' + (danger ? " danger" : "") + '" data-r="1">' + esc(verb) + "</button></div></div>";
      document.body.appendChild(wrap);
      var ok = wrap.querySelector('[data-r="1"]');
      ok.focus();
      function done(v) { document.removeEventListener("keydown", key, true); wrap.remove(); if (prev && prev.focus) prev.focus(); resolve(v); }
      function key(e) {
        if (e.key === "Escape") { e.preventDefault(); done(false); }
        else if (e.key === "Tab") { var f = wrap.querySelectorAll("button"); var a = f[0], b = f[f.length - 1]; if (e.shiftKey && document.activeElement === a) { e.preventDefault(); b.focus(); } else if (!e.shiftKey && document.activeElement === b) { e.preventDefault(); a.focus(); } }
      }
      document.addEventListener("keydown", key, true);
      wrap.addEventListener("click", function (e) { var r = e.target.getAttribute && e.target.getAttribute("data-r"); if (r != null) done(r === "1"); else if (e.target === wrap) done(false); });
    });
  };

  /* ── Odometer ──────────────────────────────────────────────────────── */
  var odoStyle = document.createElement("style");
  odoStyle.textContent =
    ".odo{display:inline-flex;align-items:flex-start;white-space:pre}" +
    ".odo-col{display:inline-block;height:1.12em;overflow:hidden;vertical-align:top;width:.6em}" +
    ".odo-strip{display:flex;flex-direction:column;transition:transform var(--t,900ms) cubic-bezier(.16,1,.3,1) var(--dl,0ms);transform:translateY(calc(var(--from,0) * -1.12em))}" +
    ".odo-strip.go{transform:translateY(calc(var(--to,0) * -1.12em))}" +
    ".odo-strip i{font-style:normal;display:block;height:1.12em;line-height:1.12em}" +
    ".odo-sym{display:inline-block;height:1.12em;line-height:1.12em}";
  document.head.appendChild(odoStyle);
  UI.odo = function (el, text) {
    if (!el) return;
    text = String(text);
    var prev = el.getAttribute("data-odo") || "";
    if (prev === text) return;
    el.setAttribute("data-odo", text);
    el.setAttribute("aria-label", text);
    el.classList.add("odo");
    var digits = "0123456789".split("").map(function (d) { return "<i>" + d + "</i>"; }).join("");
    var pd = prev.replace(/\D/g, ""), pi = pd.length - 1;
    var chars = text.split(""), out = new Array(chars.length), nDigits = chars.filter(function (c) { return /\d/.test(c); }).length, k = 0;
    // walk right→left so the least-significant digit pairs with the previous least-significant digit
    for (var i = chars.length - 1; i >= 0; i--) {
      var c = chars[i];
      if (/\d/.test(c)) {
        var from = pi >= 0 ? +pd[pi] : 0; pi--;
        out[i] = '<span class="odo-col" aria-hidden="true"><span class="odo-strip" data-to="' + c + '" style="--from:' + from + ";--dl:" + Math.min(k * 45, 360) + 'ms">' + digits + "</span></span>"; k++;
      } else out[i] = '<span class="odo-sym" aria-hidden="true">' + esc(c) + "</span>";
    }
    el.innerHTML = out.join("");
    var strips = el.querySelectorAll(".odo-strip");
    if (reduced()) { strips.forEach(function (s) { s.style.transition = "none"; s.style.setProperty("--to", s.dataset.to); s.classList.add("go"); }); return; }
    requestAnimationFrame(function () { requestAnimationFrame(function () {
      strips.forEach(function (s) { s.style.setProperty("--to", s.dataset.to); s.classList.add("go"); });
    }); });
  };
  UI.odoAll = function (scope) {
    (scope || document).querySelectorAll("[data-odo-text]").forEach(function (el) { UI.odo(el, el.getAttribute("data-odo-text")); });
  };

  /* ── Text decode ───────────────────────────────────────────────────── */
  var GLYPHS = "abcdefghijklmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ0123456789";
  UI.decode = function (el, finalText) {
    if (!el) return;
    var final = finalText != null ? String(finalText) : (el.getAttribute("data-final") || el.textContent);
    el.setAttribute("data-final", final);
    el.setAttribute("aria-label", final);
    if (el._decodeRaf) cancelAnimationFrame(el._decodeRaf);
    if (reduced() || !final.trim()) { el.textContent = final; return; }
    var start = performance.now(), per = 38, dur = Math.min(1100, 260 + final.length * per);
    (function frame(now) {
      var p = (now - start) / dur, lock = Math.floor(Math.min(1, p) * final.length), s = "";
      for (var i = 0; i < final.length; i++) {
        var ch = final[i];
        s += (i < lock || ch === " " || /[^A-Za-z0-9]/.test(ch)) ? ch : GLYPHS[Math.floor(Math.random() * GLYPHS.length)];
      }
      el.textContent = s;
      if (p < 1) el._decodeRaf = requestAnimationFrame(frame); else el.textContent = final;
    })(start);
  };

  /* ── Title rise: a short fade and lift; restarts on every visit ────── */
  UI.rise = function (els) {
    Array.prototype.forEach.call(els || [], function (el, i) {
      el.classList.remove("title-in");
      void el.offsetWidth;
      el.style.animationDelay = i ? "80ms" : "";
      el.classList.add("title-in");
    });
  };

  /* ── Delete collapse ───────────────────────────────────────────────── */
  UI.collapse = function (el) {
    return new Promise(function (resolve) {
      if (!el || reduced()) { resolve(); return; }
      var h = el.getBoundingClientRect().height;
      el.style.height = h + "px"; el.style.boxSizing = "border-box";
      void el.offsetHeight;
      el.classList.add("collapsing");
      el.style.height = "0px"; el.style.paddingTop = el.style.paddingBottom = "0px"; el.style.marginTop = el.style.marginBottom = "0px"; el.style.borderWidth = "0px";
      var done = false; var fin = function () { if (!done) { done = true; resolve(); } };
      el.addEventListener("transitionend", function (e) { if (e.propertyName === "height") fin(); });
      setTimeout(fin, 520);
    });
  };

  /* ── Swipe tray on order rows (touch) ──────────────────────────────── */
  var openSwipe = null, swallow = 0;
  function closeSwipe(w) { if (!w) return; w.classList.remove("open"); var r = w.querySelector(":scope > .dash-order-row"); if (r) r.style.transform = ""; if (openSwipe === w) openSwipe = null; }
  document.addEventListener("pointerdown", function (e) {
    if (e.pointerType === "mouse") return;
    var w = e.target.closest && e.target.closest(".swipe-wrap");
    if (openSwipe && openSwipe !== w && !(e.target.closest && e.target.closest(".swipe-tray"))) closeSwipe(openSwipe);
    if (!w || !w.querySelector(".swipe-tray button") || (e.target.closest && e.target.closest("button, a, input, select, textarea") && !e.target.closest(".dash-order-main"))) return;
    var row = w.querySelector(":scope > .dash-order-row"), tray = w.querySelector(".swipe-tray");
    var tw = tray.offsetWidth, sx = e.clientX, sy = e.clientY, base = w.classList.contains("open") ? -tw : 0, dx = 0, mode = null;
    function move(ev) {
      var mx = ev.clientX - sx, my = ev.clientY - sy;
      if (!mode) { if (Math.abs(mx) < 8 && Math.abs(my) < 8) return; mode = Math.abs(mx) > Math.abs(my) ? "x" : "y"; if (mode === "x") w.classList.add("dragging"); }
      if (mode !== "x") return;
      dx = Math.max(-tw - 24, Math.min(0, base + mx)); row.style.transform = "translateX(" + dx + "px)";
    }
    function up() {
      document.removeEventListener("pointermove", move); document.removeEventListener("pointerup", up); document.removeEventListener("pointercancel", up);
      w.classList.remove("dragging");
      if (mode !== "x") return;
      swallow = Date.now();
      if (dx < -tw / 3) { w.classList.add("open"); row.style.transform = "translateX(" + -tw + "px)"; openSwipe = w; } else closeSwipe(w);
    }
    document.addEventListener("pointermove", move); document.addEventListener("pointerup", up); document.addEventListener("pointercancel", up);
  });
  document.addEventListener("click", function (e) { if (Date.now() - swallow < 350 && e.target.closest && e.target.closest(".swipe-wrap")) { e.stopPropagation(); e.preventDefault(); } }, true);

  /* ── Drag-lift panels (Home) ───────────────────────────────────────── */
  UI.dragLift = function (container, storeKey) {
    if (!container) return;
    try {
      var saved = JSON.parse(localStorage.getItem(storeKey) || "[]");
      saved.forEach(function (id) { var p = container.querySelector('[data-panel="' + id + '"]'); if (p) container.appendChild(p); });
    } catch (_) {}
    function persist() { try { localStorage.setItem(storeKey, JSON.stringify([].map.call(container.querySelectorAll("[data-panel]"), function (p) { return p.getAttribute("data-panel"); }))); } catch (_) {} }
    container.addEventListener("pointerdown", function (e) {
      var grip = e.target.closest && e.target.closest("[data-grip]"); if (!grip) return;
      var panel = grip.closest("[data-panel]"); if (!panel) return;
      e.preventDefault();
      var nat = panel.getBoundingClientRect(), ox = e.clientX - nat.left, oy = e.clientY - nat.top;
      panel.classList.add("is-lifted"); panel.setPointerCapture && panel.setPointerCapture(e.pointerId);
      function place(ev) {
        panel.style.setProperty("--dx", "0px"); panel.style.setProperty("--dy", "0px");
        var n = panel.getBoundingClientRect();
        panel.style.setProperty("--dx", (ev.clientX - ox - n.left) + "px"); panel.style.setProperty("--dy", (ev.clientY - oy - n.top) + "px");
      }
      function move(ev) {
        place(ev);
        var others = [].filter.call(container.querySelectorAll("[data-panel]"), function (p) { return p !== panel; });
        for (var i = 0; i < others.length; i++) {
          var r = others[i].getBoundingClientRect();
          if (ev.clientX > r.left && ev.clientX < r.right && ev.clientY > r.top && ev.clientY < r.bottom) {
            var after = panel.compareDocumentPosition(others[i]) & Node.DOCUMENT_POSITION_FOLLOWING;
            container.insertBefore(panel, after ? others[i].nextSibling : others[i]); place(ev); break;
          }
        }
      }
      function up() {
        panel.removeEventListener("pointermove", move); panel.removeEventListener("pointerup", up); panel.removeEventListener("pointercancel", up);
        panel.style.setProperty("--dx", "0px"); panel.style.setProperty("--dy", "0px");
        setTimeout(function () { panel.classList.remove("is-lifted"); }, 220); persist();
      }
      panel.addEventListener("pointermove", move); panel.addEventListener("pointerup", up); panel.addEventListener("pointercancel", up);
      move(e);
    });
    container.addEventListener("keydown", function (e) {
      var grip = e.target.closest && e.target.closest("[data-grip]"); if (!grip || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
      var panel = grip.closest("[data-panel]"), sib = e.key === "ArrowUp" ? panel.previousElementSibling : panel.nextElementSibling;
      if (!sib) return; e.preventDefault();
      container.insertBefore(panel, e.key === "ArrowUp" ? sib : sib.nextSibling); grip.focus(); persist();
    });
  };

  /* ── Depth carousel ────────────────────────────────────────────────── */
  UI.depth = function (track, dots) {
    if (!track) return;
    var cards = [].slice.call(track.querySelectorAll(".depth-card"));
    var pending = false;
    function update() {
      pending = false;
      var c = track.getBoundingClientRect(), mid = c.left + c.width / 2, best = 0, bd = 1e9;
      cards.forEach(function (card, i) {
        var r = card.getBoundingClientRect(), d = (r.left + r.width / 2 - mid) / (r.width * 0.82), a = Math.min(1, Math.abs(d));
        card.style.setProperty("--s", (1 - 0.15 * a).toFixed(3));
        card.style.setProperty("--r", (-Math.max(-1, Math.min(1, d)) * 24).toFixed(1) + "deg");
        card.style.setProperty("--o", (1 - 0.5 * a).toFixed(3));
        card.style.zIndex = String(100 - Math.round(a * 50));
        if (Math.abs(d) < bd) { bd = Math.abs(d); best = i; }
      });
      if (dots) [].forEach.call(dots.children, function (d, i) { d.classList.toggle("on", i === best); });
    }
    track.addEventListener("scroll", function () { if (!pending) { pending = true; requestAnimationFrame(update); } }, { passive: true });
    window.addEventListener("resize", update);
    requestAnimationFrame(function () { var mid = cards[0]; if (mid) track.scrollLeft = mid.offsetLeft - (track.clientWidth - mid.offsetWidth) / 2; update(); });
  };

  /* ── Avatar fan: tap to open on touch ──────────────────────────────── */
  document.addEventListener("click", function (e) {
    var f = e.target.closest && e.target.closest(".fan");
    document.querySelectorAll(".fan.open").forEach(function (o) { if (o !== f) o.classList.remove("open"); });
    if (f) f.classList.toggle("open");
  });
})();

/* Show the "swipe for actions" hint only when an order list actually has a tray. */
document.addEventListener("DOMContentLoaded", function () {
  var box = document.getElementById("ordersBox"), hint = document.getElementById("swipeHint");
  if (!box || !hint) return;
  new MutationObserver(function () { hint.classList.toggle("has-actions", !!box.querySelector(".swipe-tray")); }).observe(box, { childList: true, subtree: true });
});

/* ── Loading feedback: top progress bar while requests run, busy state on sign-in ── */
(function () {
  var bar = null, active = 0, timer = null;
  function ensure() { if (bar) return bar; bar = document.createElement("div"); bar.className = "topbar"; document.body.appendChild(bar); return bar; }
  function start() { active++; if (active > 1) return; clearTimeout(timer); var b = ensure(); b.className = "topbar run"; }
  function end() { active = Math.max(0, active - 1); if (active) return; var b = ensure(); b.className = "topbar done"; timer = setTimeout(function () { b.className = "topbar"; }, 400); }
  var orig = window.fetch;
  if (orig) window.fetch = function () {
    var args = arguments, url = String(args[0] && args[0].url || args[0] || "");
    if (url.indexOf("/api/") === -1) return orig.apply(this, args);
    document.body && start();
    return orig.apply(this, args).then(function (r) { end(); return r; }, function (e) { end(); throw e; });
  };
  document.addEventListener("submit", function (e) {
    var f = e.target, label = f.getAttribute && f.getAttribute("data-busy"); if (!label) return;
    var b = f.querySelector('button[type="submit"]'); if (!b) return;
    setTimeout(function () { b.disabled = true; b.classList.add("is-busy"); b.textContent = label + "…"; }, 0);
  });
  window.addEventListener("pageshow", function (e) { if (e.persisted) document.querySelectorAll("button.is-busy").forEach(function (b) { b.disabled = false; b.classList.remove("is-busy"); }); });
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest("a[href^='/']"); if (!a || a.target || e.metaKey || e.ctrlKey || e.defaultPrevented) return;
    if (document.body) { ensure().className = "topbar run"; }
  });
})();

/* Phone bottom nav: keep Home, Orders, New order and Clients; everything else goes behind "More".
   Skipped when five or fewer tabs exist (field reps see three). The side bar on wide screens shows all. */
document.addEventListener("DOMContentLoaded", function () {
  var bar = document.querySelector(".tab-bar");
  var inner = bar && bar.querySelector(".tab-bar-inner");
  if (!inner) return;
  var tabs = Array.prototype.slice.call(inner.querySelectorAll(":scope > .tab-btn"));
  if (tabs.length <= 5) return;
  // Dashboard tabs are buttons that switch pages in place; the new-order page uses plain links.
  var KEY = ["home", "orders", "clients"];
  function isKey(t) {
    if (t.classList.contains("tab-new")) return true;
    var href = t.getAttribute("href");
    if (href) return href === "/" || href === "/orders" || href === "/clients";
    return KEY.indexOf((t.id || "").replace("page-tab-", "")) !== -1;
  }
  var overflow = tabs.filter(function (t) { return !isKey(t); });
  if (!overflow.length) return;
  overflow.forEach(function (a) { a.classList.add("tab-overflow"); });

  var more = document.createElement("button");
  more.type = "button"; more.className = "tab-btn tab-more";
  more.setAttribute("aria-haspopup", "true"); more.setAttribute("aria-expanded", "false");
  more.innerHTML = '<svg class="icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="5" cy="12" r="1.2"/><circle cx="12" cy="12" r="1.2"/><circle cx="19" cy="12" r="1.2"/></svg>More';
  inner.appendChild(more);

  var sheet = document.createElement("div");
  sheet.className = "more-sheet"; sheet.setAttribute("role", "menu");
  var items = overflow.map(function (a) {
    var l = a.cloneNode(true);
    l.removeAttribute("id"); l.className = ""; l.setAttribute("role", "menuitem");
    sheet.appendChild(l);
    return l;
  });
  var backdrop = document.createElement("div"); backdrop.className = "more-backdrop";
  document.body.appendChild(backdrop); document.body.appendChild(sheet);
  bar.classList.add("has-more");

  function setOpen(open) {
    if (open) document.documentElement.style.setProperty("--nav-h", bar.offsetHeight + "px");
    sheet.classList.toggle("open", open); backdrop.classList.toggle("open", open);
    more.setAttribute("aria-expanded", open ? "true" : "false");
  }
  // The page code re-marks the active tab on every navigation; mirror it onto More and the sheet.
  function syncActive() {
    var any = false;
    overflow.forEach(function (a, i) {
      var on = a.classList.contains("active"); any = any || on;
      items[i].classList.toggle("active", on);
    });
    more.classList.toggle("active", any);
  }
  syncActive();
  new MutationObserver(syncActive).observe(inner, { attributes: true, attributeFilter: ["class"], subtree: true });
  sheet.addEventListener("click", function () { setOpen(false); });
  more.addEventListener("click", function () { setOpen(!sheet.classList.contains("open")); });
  backdrop.addEventListener("click", function () { setOpen(false); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") setOpen(false); });
});
