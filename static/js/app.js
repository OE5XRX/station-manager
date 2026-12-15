/* OE5XRX Station Manager — client interactions
   All event handlers are delegated so templates stay declarative.
   CSP: no inline JS; this file loaded via <script src>. */

(function () {
  "use strict";

  // i18n: globals from Django's JavaScriptCatalog (loaded before this file);
  // identity fallback under Node (tests/js) or if the catalog failed to load.
  // Function-scoped so classic <script> files never collide.
  var gettext = globalThis.gettext || function (s) { return s; };
  var interpolate = globalThis.interpolate || function (fmt, obj, named) {
    if (named) return fmt.replace(/%\(\s*([^)]+)\s*\)s/g, function (m, k) { return String(obj[k]); });
    return fmt.replace(/%s/g, function () { return String(obj.shift()); });
  };
  function fmt(text, values) { return interpolate(text, values, true); }

  // Live pill labels for station status codes (same wording as the model's
  // choices); an unknown code falls back to the raw code.
  var STATUS_LABELS = {
    online: gettext("Online"),
    offline: gettext("Offline"),
    updating: gettext("Updating"),
    error: gettext("Error"),
  };
  // Deployment/result pills use the server-translated ``status_label`` of the
  // WS payload (deployments.consumers.with_status_labels); the map above only
  // covers station statuses.
  function statusLabel(code, serverLabel) {
    if (typeof serverLabel === "string" && serverLabel) return serverLabel.toUpperCase();
    var c = String(code);
    var label = Object.prototype.hasOwnProperty.call(STATUS_LABELS, c) ? STATUS_LABELS[c] : c.replace(/_/g, " ");
    return label.toUpperCase();
  }

  // ---------------------------------------------------------------------------
  // Theme
  // ---------------------------------------------------------------------------
  var THEME_KEY = "oe5xrx.theme";
  function tok(name) {
    return getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  }
  function termThemeFromTokens() {
    return { background: tok("--term-bg"), foreground: tok("--ink-0"),
             cursor: tok("--accent"), cursorAccent: tok("--on-accent-ink"),
             selectionBackground: tok("--accent-tint") };
  }
  function applyTheme(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    document.dispatchEvent(new CustomEvent("oe5xrx:themechange"));
    try { localStorage.setItem(THEME_KEY, theme); } catch (_) {}
  }
  var savedTheme;
  try { savedTheme = localStorage.getItem(THEME_KEY); } catch (_) { savedTheme = null; }
  if (savedTheme === "light" || savedTheme === "dark") {
    applyTheme(savedTheme);
  } else {
    applyTheme("dark");
  }

  document.addEventListener("click", function (e) {
    var t = e.target.closest("[data-theme-toggle]");
    if (!t) return;
    var cur = document.documentElement.getAttribute("data-theme") || "dark";
    applyTheme(cur === "dark" ? "light" : "dark");
  });

  // ---------------------------------------------------------------------------
  // Sidebar (mobile)
  // ---------------------------------------------------------------------------
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-menu-toggle]");
    if (btn) {
      var sb = document.querySelector(".sidebar");
      if (sb) sb.classList.toggle("is-open");
      return;
    }
    var backdrop = e.target.closest(".sidebar-backdrop");
    if (backdrop) {
      var sb2 = document.querySelector(".sidebar");
      if (sb2) sb2.classList.remove("is-open");
    }
  });

  // ---------------------------------------------------------------------------
  // Flash auto-dismiss
  // ---------------------------------------------------------------------------
  function dismissFlash(el) {
    if (!el) return;
    el.style.transition = "opacity .3s, transform .3s";
    el.style.opacity = "0";
    el.style.transform = "translateX(20px)";
    setTimeout(function () { el.remove(); }, 320);
  }
  document.addEventListener("click", function (e) {
    var closeBtn = e.target.closest(".flash-close");
    if (closeBtn) dismissFlash(closeBtn.closest(".flash"));
  });
  document.querySelectorAll(".flash").forEach(function (el) {
    setTimeout(function () { dismissFlash(el); }, 7000);
  });

  // ---------------------------------------------------------------------------
  // Copy-to-clipboard
  // ---------------------------------------------------------------------------
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-copy]");
    if (!btn) return;
    var targetSel = btn.getAttribute("data-copy");
    var target = document.querySelector(targetSel);
    if (!target) return;
    var text = target.innerText || target.textContent || "";
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { flashCopied(btn); });
    } else {
      var ta = document.createElement("textarea");
      ta.value = text;
      ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta);
      ta.select();
      try { document.execCommand("copy"); flashCopied(btn); } catch (_) {}
      document.body.removeChild(ta);
    }
  });
  function flashCopied(btn) {
    var original = btn.textContent;
    btn.textContent = "COPIED";
    btn.classList.add("copied");
    setTimeout(function () { btn.textContent = original; btn.classList.remove("copied"); }, 1600);
  }

  // ---------------------------------------------------------------------------
  // Tabs (aria-driven)
  // ---------------------------------------------------------------------------
  document.addEventListener("click", function (e) {
    var tab = e.target.closest("[data-tab]");
    if (!tab) return;
    e.preventDefault();
    var name = tab.getAttribute("data-tab");
    var group = tab.closest("[data-tabs]");
    if (!group) return;
    group.querySelectorAll("[data-tab]").forEach(function (t) {
      t.classList.toggle("active", t === tab);
      t.setAttribute("aria-selected", t === tab ? "true" : "false");
    });
    var container = group.parentElement;
    var panels = container.querySelectorAll("[data-tab-panel]");
    panels.forEach(function (p) {
      p.hidden = p.getAttribute("data-tab-panel") !== name;
    });
    try { history.replaceState(null, "", "#" + name); } catch (_) {}
  });
  // Link that switches to a tab of the page's tab group (e.g. Inventory -> Metrics).
  document.addEventListener("click", function (e) {
    var link = e.target.closest("[data-tab-link]");
    if (!link) return;
    var target = document.querySelector('[data-tabs] [data-tab="' + link.getAttribute("data-tab-link") + '"]');
    if (!target) return;
    e.preventDefault();
    target.click();
    target.focus();
    target.scrollIntoView({ block: "nearest" });
  });
  if (location.hash) {
    var h = location.hash.substring(1);
    var initial = document.querySelector('[data-tab="' + h + '"]');
    if (initial) initial.click();
  }

  // ---------------------------------------------------------------------------
  // Dropdown menu
  // ---------------------------------------------------------------------------
  document.addEventListener("click", function (e) {
    var trigger = e.target.closest("[data-menu-trigger]");
    if (trigger) {
      var m = trigger.closest(".menu");
      if (m) {
        document.querySelectorAll(".menu.is-open").forEach(function (x) { if (x !== m) x.classList.remove("is-open"); });
        m.classList.toggle("is-open");
      }
      return;
    }
    if (!e.target.closest(".menu-list")) {
      document.querySelectorAll(".menu.is-open").forEach(function (x) { x.classList.remove("is-open"); });
    }
  });

  // ---------------------------------------------------------------------------
  // Live UTC clock
  // ---------------------------------------------------------------------------
  var clock = document.querySelector("[data-utc-clock]");
  function pad(n) { return (n < 10 ? "0" : "") + n; }
  function tick() {
    if (!clock) return;
    var d = new Date();
    var utc = pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()) + ":" + pad(d.getUTCSeconds());
    clock.textContent = utc;
  }
  if (clock) { tick(); setInterval(tick, 1000); }

  // ---------------------------------------------------------------------------
  // Stations WebSocket
  // ---------------------------------------------------------------------------
  function connectStationsWS() {
    var enabled = document.querySelector("[data-ws-stations]");
    if (!enabled) return;
    var proto = location.protocol === "https:" ? "wss:" : "ws:";
    var url = proto + "//" + location.host + "/ws/stations/status/";
    var ws, retry = 0;
    function connect() {
      try { ws = new WebSocket(url); } catch (_) { scheduleReconnect(); return; }
      ws.addEventListener("open", function () { retry = 0; setBadge(true); });
      ws.addEventListener("close", function (ev) {
        setBadge(false);
        if (ev.code === 4401 || ev.code === 4403) return; // denied: retrying cannot help
        scheduleReconnect();
      });
      ws.addEventListener("error", function () { try { ws.close(); } catch (_) {} });
      ws.addEventListener("message", function (ev) {
        var data;
        try { data = JSON.parse(ev.data); } catch (_) { return; }
        applyStationUpdate(data);
      });
    }
    function scheduleReconnect() {
      retry += 1;
      var wait = Math.min(30000, 1000 * Math.pow(1.6, retry));
      setTimeout(connect, wait);
    }
    function setBadge(on) {
      document.querySelectorAll("[data-ws-indicator]").forEach(function (b) {
        b.classList.toggle("is-live", on);
        b.textContent = on ? gettext("LIVE") : gettext("RECONNECTING");
      });
    }
    connect();
  }
  function setPill(el, statusClass, labelText) {
    if (!el) return;
    el.className = "pill pill-" + statusClass;
    // Rebuild children safely (no innerHTML with dynamic data)
    while (el.firstChild) el.removeChild(el.firstChild);
    var dot = document.createElement("span");
    dot.className = "dot";
    el.appendChild(dot);
    el.appendChild(document.createTextNode(labelText));
  }
  function applyStationUpdate(data) {
    if (!data || !data.id) return;
    var row = document.querySelector('[data-station-id="' + Number(data.id) + '"]');
    if (!row) return;
    var statusCell = row.querySelector("[data-station-status]");
    if (statusCell) {
      var status = String(data.status || "offline");
      setPill(statusCell, status, statusLabel(status));
    }
    var verCell = row.querySelector("[data-station-version]");
    if (verCell && data.current_os_version) verCell.textContent = data.current_os_version;
    var ipCell = row.querySelector("[data-station-ip]");
    if (ipCell && data.last_ip_address) ipCell.textContent = data.last_ip_address;
    var seenCell = row.querySelector("[data-station-seen]");
    if (seenCell && data.last_seen) seenCell.textContent = relativeTime(data.last_seen);
  }

  function relativeTime(iso) {
    try {
      var d = new Date(iso);
      var diff = (Date.now() - d.getTime()) / 1000;
      if (diff < 60) return fmt(gettext("%(n)ss ago"), { n: Math.floor(diff) });
      if (diff < 3600) return fmt(gettext("%(n)sm ago"), { n: Math.floor(diff / 60) });
      if (diff < 86400) return fmt(gettext("%(n)sh ago"), { n: Math.floor(diff / 3600) });
      return fmt(gettext("%(n)sd ago"), { n: Math.floor(diff / 86400) });
    } catch (_) { return "-"; }
  }

  // ---------------------------------------------------------------------------
  // Deployments WebSocket
  // ---------------------------------------------------------------------------
  function connectDeploymentsWS() {
    var enabled = document.querySelector("[data-ws-deployments]");
    if (!enabled) return;
    var proto = location.protocol === "https:" ? "wss:" : "ws:";
    var url = proto + "//" + location.host + "/ws/deployments/status/";
    var ws, retry = 0;
    function connect() {
      try { ws = new WebSocket(url); } catch (_) { scheduleReconnect(); return; }
      ws.addEventListener("open", function () { retry = 0; });
      ws.addEventListener("close", function (ev) {
        if (ev.code === 4401 || ev.code === 4403) return; // denied: retrying cannot help
        scheduleReconnect();
      });
      ws.addEventListener("error", function () { try { ws.close(); } catch (_) {} });
      ws.addEventListener("message", function (ev) {
        var data;
        try { data = JSON.parse(ev.data); } catch (_) { return; }
        applyDeploymentUpdate(data);
      });
    }
    function scheduleReconnect() {
      retry += 1;
      var wait = Math.min(30000, 1000 * Math.pow(1.6, retry));
      setTimeout(connect, wait);
    }
    connect();
  }
  function applyDeploymentUpdate(data) {
    if (!data || !data.deployment_id) return;
    var d = document.querySelector('[data-deployment-id="' + Number(data.deployment_id) + '"]');
    if (!d) return;
    if (data.progress) {
      var bar = d.querySelector("[data-deployment-bar]");
      if (bar) bar.style.width = Number(data.progress.percentage) + "%";
      var pctLabel = d.querySelector("[data-deployment-pct]");
      if (pctLabel) pctLabel.textContent = data.progress.percentage + "%";
      var totals = d.querySelector("[data-deployment-totals]");
      if (totals) totals.textContent = fmt(gettext("%(completed)s / %(total)s OK · %(failed)s FAIL"), {
        completed: data.progress.completed, total: data.progress.total, failed: data.progress.failed,
      });
    }
    if (data.status) {
      var s = d.querySelector("[data-deployment-status]");
      if (s) {
        var st = String(data.status).replace("_", "-");
        s.className = "pill pill-" + st;
        s.textContent = statusLabel(data.status, data.status_label);
      }
    }
    if (data.result) {
      var row = document.querySelector('[data-result-id="' + Number(data.result.id) + '"]');
      if (row) {
        var sc = row.querySelector("[data-result-status]");
        if (sc) {
          sc.className = "pill pill-" + String(data.result.status);
          sc.textContent = statusLabel(data.result.status, data.result.status_label);
        }
      }
    }
  }

  // ---------------------------------------------------------------------------
  // Terminal (xterm.js)
  // ---------------------------------------------------------------------------
  function initTerminal() {
    var host = document.getElementById("xterm-container");
    if (!host || typeof Terminal === "undefined") return;
    var stationId = host.getAttribute("data-station-id");
    if (!stationId) return;

    var term = new Terminal({
      cursorBlink: true,
      fontFamily: '"IBM Plex Mono", ui-monospace, monospace',
      fontSize: 13,
      theme: termThemeFromTokens(),
    });
    term.open(host);
    document.addEventListener("oe5xrx:themechange", function () {
      term.options.theme = termThemeFromTokens();
    });

    var ws = null;
    var userClosed = false;
    var backoff = 1000;
    var BACKOFF_MAX = 15000;
    var MAX_ATTEMPTS = 8;
    var attempts = 0;

    function color(s, c) { return "\x1b[" + c + "m" + s + "\x1b[0m"; }

    // The shell needs a fresh second factor: offer the link, never redirect
    // mid-session (the user may have unsaved terminal state).
    function showStepUp(url) {
      if (document.getElementById("xterm-stepup")) return;
      var notice = document.createElement("div");
      notice.id = "xterm-stepup";
      notice.className = "mt-2";
      notice.setAttribute("role", "alert");
      var link = document.createElement("a");
      link.className = "btn btn-primary btn-sm";
      link.href = url;
      link.textContent = gettext("Confirm second factor");
      notice.appendChild(link);
      host.parentNode.insertBefore(notice, host.nextSibling);
    }

    function connect() {
      var proto = location.protocol === "https:" ? "wss:" : "ws:";
      term.write(color(fmt(gettext("Connecting to station #%(id)s..."), { id: stationId }), "90") + "\r\n");
      ws = new WebSocket(proto + "//" + location.host + "/ws/terminal/" + stationId + "/");

      ws.addEventListener("open", function () {
        attempts = 0; backoff = 1000;
        term.write(color(gettext("[ connected ]"), "32") + "\r\n");
      });
      ws.addEventListener("message", function (ev) {
        try {
          var payload = JSON.parse(ev.data);
          if (payload.type === "output") term.write(payload.data);
          else if (payload.type === "closed")
            term.write("\r\n" + color(fmt(gettext("[ closed: %(reason)s ]"), { reason: payload.reason || "" }), "31") + "\r\n");
          else if (payload.type === "error") {
            userClosed = true;  // an operational reject is not worth retrying
            if (payload.code === "mfa_required" && payload.stepup_url) showStepUp(payload.stepup_url);
            term.write("\r\n" + color("[ " + (payload.message || payload.reason || gettext("rejected")) + " ]", "31") + "\r\n");
          }
        } catch (_) {}
      });
      ws.addEventListener("close", function (ev) {
        if (userClosed) {
          term.write("\r\n" + color(fmt(gettext("[ disconnected: %(code)s ]"), { code: ev.code }), "33") + "\r\n");
          return;
        }
        if (attempts >= MAX_ATTEMPTS) {
          term.write("\r\n" + color(fmt(
            gettext("[ disconnected — giving up after %(n)s attempts; refresh to retry ]"), { n: MAX_ATTEMPTS }
          ), "31") + "\r\n");
          return;
        }
        attempts += 1;
        term.write("\r\n" + color(fmt(gettext("[ reconnecting… (%(n)s/%(max)s) ]"), { n: attempts, max: MAX_ATTEMPTS }), "33") + "\r\n");
        setTimeout(connect, backoff);
        backoff = Math.min(backoff * 2, BACKOFF_MAX);
      });
    }

    term.onData(function (data) {
      if (ws && ws.readyState === WebSocket.OPEN)
        ws.send(JSON.stringify({ type: "input", data: data }));
    });

    var restartBtn = document.getElementById("xterm-restart");
    if (restartBtn) {
      restartBtn.addEventListener("click", function () {
        if (ws && ws.readyState === WebSocket.OPEN) {
          term.write("\r\n" + color(gettext("[ restarting shell… ]"), "33") + "\r\n");
          ws.send(JSON.stringify({ type: "restart" }));
        }
      });
    }

    connect();
  }

  // ---------------------------------------------------------------------------
  // HTMX CSRF
  // ---------------------------------------------------------------------------
  if (document.body) {
    document.body.addEventListener("htmx:configRequest", function (ev) {
      var token = document.querySelector('[name="csrfmiddlewaretoken"]');
      if (token) ev.detail.headers["X-CSRFToken"] = token.value;
    });
  }

  // ---------------------------------------------------------------------------
  // Hidden-tab poll gate: cancel htmx requests of [data-poll-visible-only]
  // elements while the tab is hidden, so a background tab never keeps the
  // rolling session alive. The `every` timer keeps ticking and resumes on its
  // own once visible. Replaces `[!document.hidden]` trigger filters, which htmx
  // evals via Function() and which fail open under a CSP without unsafe-eval.
  // ---------------------------------------------------------------------------
  document.addEventListener("htmx:beforeRequest", function (ev) {
    if (!document.hidden) return;
    var elt = (ev.detail && ev.detail.elt) || ev.target;
    if (elt && elt.hasAttribute && elt.hasAttribute("data-poll-visible-only")) ev.preventDefault();
  });

  // ---------------------------------------------------------------------------
  // Confirm prompt on forms/buttons with data-confirm
  // ---------------------------------------------------------------------------
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form || !form.matches || !form.matches("[data-confirm]")) return;
    var msg = form.getAttribute("data-confirm");
    if (!window.confirm(msg)) e.preventDefault();
  });
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("button[data-confirm], a[data-confirm]");
    if (!btn) return;
    if (btn.closest("form[data-confirm]")) return; // handled above
    var msg = btn.getAttribute("data-confirm");
    if (!window.confirm(msg)) { e.preventDefault(); e.stopPropagation(); }
  });

  // ---------------------------------------------------------------------------
  // Language switcher + generic submit-on-change
  // ---------------------------------------------------------------------------
  document.addEventListener("change", function (e) {
    var sel = e.target.closest("[data-lang-select]");
    if (sel) {
      var form = sel.closest("[data-lang-form]");
      if (form) form.submit();
      return;
    }
    var soc = e.target.closest("[data-submit-on-change]");
    if (soc) {
      var f = soc.closest("form");
      if (f && typeof f.requestSubmit === "function") f.requestSubmit();
      else if (f) f.submit();
    }
  });

  // ---------------------------------------------------------------------------
  // Scope toggle (firmware target form): show only the fields that belong to
  // the selected scope. Hidden selects are disabled so stale values aren't
  // submitted; without JS all fields stay visible and the server validates.
  // ---------------------------------------------------------------------------
  function applyScope(sel) {
    var form = sel.closest("form");
    if (!form) return;
    var scope = sel.value;
    form.querySelectorAll("[data-scope-field]").forEach(function (field) {
      var name = field.getAttribute("data-scope-field");
      var show = name === "canary_group" ? scope === "fleet" : name === scope;
      var group = field.closest(".form-group") || field;
      group.hidden = !show;
      field.disabled = !show;
    });
  }
  document.addEventListener("change", function (e) {
    var sel = e.target.closest("[data-scope-select]");
    if (sel) applyScope(sel);
  });
  function initScopeSelects() {
    document.querySelectorAll("[data-scope-select]").forEach(applyScope);
  }

  // ---------------------------------------------------------------------------
  // Boot
  // ---------------------------------------------------------------------------
  document.addEventListener("DOMContentLoaded", function () {
    connectStationsWS();
    connectDeploymentsWS();
    initTerminal();
    initScopeSelects();
  });
})();
