

/* The operator console's browser side (DESIGN D27).
   The server renders everything; this script only keeps browser-side state
   (view, tab, theme, expanded groups, an open overlay) as attributes on
   <html>, sends writes, and swaps #app for a fresh render every 30s (120s idle) and after
   every write. No transitions: every change is instant. */
(function () {
  "use strict";
  var root = document.documentElement;
  var app = document.getElementById("app");
  var loadedRevision = root.getAttribute("data-console-revision");
  var REFRESH_MS = 30000;
  var IDLE_REFRESH_MS = 120000;
  var refreshTimer = null;
  var refreshesInFlight = 0;
  function clearRefreshTimer() {
    if (refreshTimer !== null) { clearTimeout(refreshTimer); refreshTimer = null; }
  }
  function scheduleRefresh() {
    clearRefreshTimer();
    if (document.hidden || refreshesInFlight) { return; }
    refreshTimer = setTimeout(function () {
      refreshTimer = null;
      refresh();
    }, counts().runs > 0 ? REFRESH_MS : IDLE_REFRESH_MS);
  }
  var POST_TIMEOUT_MS = 20000;
  var CAPTURE_TIMEOUT_MESSAGE = "Didn't hear back — not sure it saved. Check Backlog before resending.";
  var THEMES = ["auto", "light", "dark"];
  var openRun = null;
  var openRevert = null;
  var smallOpen = false;        // Built: the small code-review fixes are shown (client-only)
  var wrongOpen = {};           // Built: refs whose Something's wrong field is open
  var openBug = null;           // the ref whose bug sheet is open (mahler#250)
  var openRelease = null;       // the project whose release preview is open (mahler#359)
  var openCapture = false;
  var backlogFilter = "";
  var openProject = null;       // the atlas key whose Projects detail is open (mahler#1533)
  var suppressKeep = [];        // data-keep keys to drop on the next restore (mahler#251)
  var errorToastTimer = null;   // timer for auto-dismissing error toast
  var settingsDirty = false;    // never poll-refresh an unsaved settings form

  var layoutMedia = window.matchMedia("(max-width: 759px)");
  var layout = layoutMedia.matches ? "phone" : "desktop";
  function rememberSelection() {
    ["layout", "view", "tab"].forEach(function (key) {
      var value = key === "layout" ? layout : root.getAttribute("data-" + key);
      document.cookie = "mahler_" + key + "=" + encodeURIComponent(value) + "; Path=/; SameSite=Strict";
    });
  }
  function selectionUrl() {
    rememberSelection();
    var scope = root.getAttribute("data-project-scope") || "";
    return (scope ? "&project=" + encodeURIComponent(scope) : "") +
      "&layout=" + layout + "&view=" + encodeURIComponent(root.getAttribute("data-view")) +
      "&tab=" + encodeURIComponent(root.getAttribute("data-tab")) +
      "&run=" + encodeURIComponent(openRun || "") + "&revert=" + encodeURIComponent(openRevert || "") +
      "&bug=" + encodeURIComponent(openBug || "") + "&release=" + encodeURIComponent(openRelease || "") +
      "&project_detail=" + encodeURIComponent(openProject || "") +
      "&capture=" + (openCapture ? "1" : "");
  }
  layoutMedia.addEventListener("change", function () {
    layout = layoutMedia.matches ? "phone" : "desktop";
    refresh(true);
  });

  var mermaidPromise = null;
  var graphCache = Object.create(null);
  var graphQueue = Promise.resolve();
  var graphSequence = 0;

  function graphTheme() {
    var theme = root.getAttribute("data-theme") || "auto";
    return theme === "dark" || (theme === "auto" &&
      window.matchMedia("(prefers-color-scheme: dark)").matches) ? "dark" : "default";
  }

  function loadMermaid() {
    if (!mermaidPromise) {
      mermaidPromise = new Promise(function (resolve, reject) {
        var script = document.createElement("script");
        script.src = "https://cdn.jsdelivr.net/npm/mermaid@12.0.0/dist/mermaid.min.js";
        script.integrity = "sha384-xzghz1GQ5u9HCpVskeDPqMsdogD1yvuMQbEK53+wi+G70+6J1AG0L2cfi9PHjDWI";
        script.crossOrigin = "anonymous";
        script.onload = function () {
          if (window.mermaid) { resolve(window.mermaid); }
          else { reject(new Error("Mermaid unavailable")); }
        };
        script.onerror = function () { reject(new Error("Mermaid download failed; using SVG fallback")); };
        document.head.appendChild(script);
      });
    }
    return mermaidPromise;
  }

  function renderGraphs() {
    var theme = graphTheme();
    app.querySelectorAll(".grp.open .grp-graph").forEach(function (graph) {
      var key = graph.getAttribute("data-graph-key");
      if (root.getAttribute("data-" + key) !== "open") { return; }
      var src = graph.querySelector(".mermaid-src").textContent;
      if (!src) { return; }
      var cached = graphCache[key];
      function install(entry) {
        // A poll or theme change may have replaced this request meanwhile.
        if (!app.contains(graph) || graphTheme() !== theme ||
            graph.querySelector(".mermaid-src").textContent !== src) { return; }
        var out = graph.querySelector(".mermaid-out");
        if (out.innerHTML !== entry.svg) { out.innerHTML = entry.svg; }
        graph.classList.add("rendered");
      }
      if (cached && cached.src === src && cached.theme === theme) {
        if (cached.svg) { install(cached); }
        else if (cached.pending) { cached.pending.then(function () {
          if (cached.svg) { install(cached); }
        }); }
        return;
      }
      graph.classList.remove("rendered");
      graph.querySelector(".mermaid-out").innerHTML = "";
      var entry = { src: src, theme: theme };
      graphCache[key] = entry;
      // Serialize initialize/render so simultaneous projects cannot mix themes.
      entry.pending = graphQueue.then(function () { return loadMermaid(); }).then(async function (mermaid) {
        mermaid.initialize({ startOnLoad: false, securityLevel: "loose", theme: theme });
        var container = document.createElement("div");
        container.style.position = "absolute";
        container.style.visibility = "hidden";
        document.body.appendChild(container);
        try {
          var result = await mermaid.render("g-" + key + "-" + (++graphSequence), src, container);
          entry.svg = result.svg;
          install(entry);
        } finally {
          container.remove(); // also removes Mermaid's error diagram on failure
        }
      }).catch(function (err) {
        if (window.console) { console.warn("Graph uses SVG fallback", err); }
      });
      graphQueue = entry.pending;
    });
  }

  function e(value) {
    var span = document.createElement("span");
    span.textContent = value == null ? "" : String(value);
    return span.innerHTML;
  }
  function store(kind, key, value) {
    try { (kind === "local" ? localStorage : sessionStorage).setItem(key, value); } catch (e) {}
  }
  function load(kind, key) {
    try { return (kind === "local" ? localStorage : sessionStorage).getItem(key); } catch (e) { return null; }
  }
  function openGroups() {
    try { return JSON.parse(load("local", "mahler.open") || "{}"); } catch (e) { return {}; }
  }
  function counts() {
    var el = document.getElementById("counts");
    try { return JSON.parse(el ? el.textContent : "{}"); } catch (e) { return {}; }
  }

  function openNeedDetails() {
    try { return JSON.parse(load("session", "mahler.needDetails") || "[]"); }
    catch (e) { return []; }
  }
  function syncNeedDetails() {
    var open = openNeedDetails();
    var details = app.querySelectorAll("details[data-need-details]");
    for (var i = 0; i < details.length; i++) {
      details[i].open = open.indexOf(details[i].getAttribute("data-need-details")) !== -1;
    }
  }

  // expanded hold-reason rows (mahler#269): the open state lives on <html> as
  // data-why-<i>, which survives the 30s refresh; mirror it onto the row so
  // CSS can show its item list
  function syncWhy() {
    var whys = app.querySelectorAll(".why[data-why]");
    for (var w = 0; w < whys.length; w++) {
      var key = whys[w].getAttribute("data-why");
      whys[w].classList.toggle("open", root.getAttribute("data-" + key) === "open");
    }
  }

  // re-apply browser-side state to a freshly rendered #app
  var runLogTimer = null;
  function pollRunLog() {
    if (!openRun) {
      if (runLogTimer) { clearInterval(runLogTimer); runLogTimer = null; }
      return;
    }
    var panel = app.querySelector('[data-run-log="' + openRun + '"]');
    if (!panel) return;
    fetch("/api/run/" + openRun + "/log")
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (!data || !data.lines) return;
        var html = [];
        for (var i = 0; i < data.lines.length; i++) {
          var ln = data.lines[i];
          var tone = ln.tone || "mut";
          html.push('<div class="log-line">' +
                    '<span class="mono t-mut" style="flex-shrink:0">' + e(ln.t || "") + '</span>' +
                    '<span class="mono t-' + tone + '">' + e(ln.text) + '</span>' +
                    '</div>');
        }
        panel.innerHTML = html.join("");
      }).catch(function () {});
  }
  function applyBacklogFilter() {
    app.querySelectorAll("[data-backlog-project]").forEach(function (row) {
      row.hidden = !!backlogFilter && row.getAttribute("data-backlog-project") !== backlogFilter;
    });
    app.querySelectorAll("[data-backlog-filter]").forEach(function (button) {
      button.setAttribute("aria-pressed", String(button.getAttribute("data-backlog-filter") === backlogFilter));
    });
  }

  function syncBuilt() {
    var lists = app.querySelectorAll("[data-small-list]");
    for (var a = 0; a < lists.length; a++) { lists[a].hidden = !smallOpen; }
    var tg = app.querySelectorAll("[data-small-toggle]");
    for (var b = 0; b < tg.length; b++) {
      tg[b].setAttribute("aria-expanded", smallOpen ? "true" : "false");
      tg[b].textContent = (smallOpen ? "Hide " : "Show ") + tg[b].getAttribute("data-count") +
        " small fixes from code review";
    }
    var ws = app.querySelectorAll("[data-wrong-field]");
    for (var c = 0; c < ws.length; c++) { ws[c].hidden = !wrongOpen[ws[c].getAttribute("data-wrong-field")]; }
  }
  function apply() {
    syncBuilt();
    applyBacklogFilter();
    var theme = root.getAttribute("data-theme") || "auto";
    var labels = app.querySelectorAll("[data-tl]");
    for (var i = 0; i < labels.length; i++) {
      labels[i].hidden = labels[i].getAttribute("data-tl") !== theme;
    }
    var groups = openGroups();
    var gs = app.querySelectorAll("[data-group]");
    for (var j = 0; j < gs.length; j++) {
      gs[j].classList.toggle("open", !!groups[gs[j].getAttribute("data-group")]);
    }
    syncWhy();
    syncNeedDetails();
    setCapacityMode(capacityMode());
    var ovs = app.querySelectorAll("[data-run-detail]");
    var shown = false;
    for (var k = 0; k < ovs.length; k++) {
      var on = ovs[k].getAttribute("data-run-detail") === openRun;
      ovs[k].classList.toggle("show", on);
      shown = shown || on;
    }
    if (!shown) { openRun = null; }
    if (openRun) {
      if (!runLogTimer) {
        pollRunLog();
        runLogTimer = setInterval(pollRunLog, 10000);
      }
    } else {
      if (runLogTimer) { clearInterval(runLogTimer); runLogTimer = null; }
    }
    var reverts = app.querySelectorAll("[data-revert-detail]");
    var revertShown = false;
    for (var r = 0; r < reverts.length; r++) {
      var visible = reverts[r].getAttribute("data-revert-detail") === openRevert;
      reverts[r].classList.toggle("show", visible);
      revertShown = revertShown || visible;
    }
    if (!revertShown) { openRevert = null; }
    var bugs = app.querySelectorAll("[data-bug-detail]");
    var bugShown = false;
    for (var b = 0; b < bugs.length; b++) {
      var bugOn = bugs[b].getAttribute("data-bug-detail") === openBug;
      bugs[b].classList.toggle("show", bugOn);
      bugShown = bugShown || bugOn;
    }
    if (!bugShown) { openBug = null; }
    var caps = app.querySelectorAll("[data-capture-detail]");
    for (var c = 0; c < caps.length; c++) {
      caps[c].classList.toggle("show", openCapture);
    }
    var rels = app.querySelectorAll("[data-release-detail]");
    var relShown = false;
    for (var rl = 0; rl < rels.length; rl++) {
      var relOn = rels[rl].getAttribute("data-release-detail") === openRelease;
      rels[rl].classList.toggle("show", relOn);
      relShown = relShown || relOn;
      if (relOn) {
        var inp = rels[rl].querySelector(".ver-input");
        if (inp && inp.value) {
          var disp = rels[rl].querySelector(".sel-ver-display");
          if (disp) { disp.textContent = "v" + inp.value.trim(); }
          var btnTxt = rels[rl].querySelector(".sel-ver-btn-txt");
          if (btnTxt) { btnTxt.textContent = inp.value.trim(); }
        }
      }
    }
    if (!relShown) { openRelease = null; }
    var pds = app.querySelectorAll("[data-project-detail]");
    var pdShown = false;
    for (var pd = 0; pd < pds.length; pd++) {
      var pdOn = pds[pd].getAttribute("data-project-detail") === openProject;
      pds[pd].classList.toggle("show", pdOn);
      pdShown = pdShown || pdOn;
    }
    if (!pdShown) { openProject = null; }
    applyProjects();
    
    var wraps = app.querySelectorAll(".attach-wrap");
    for (var w = 0; w < wraps.length; w++) {
      var idIn = wraps[w].querySelector(".attach-id");
      var nameIn = wraps[w].querySelector(".attach-name");
      var btn = wraps[w].querySelector(".attach-btn");
      if (idIn && idIn.value) {
        btn.textContent = (nameIn ? nameIn.value : "Attached") + " ✓";
        btn.classList.add("attached");
      } else if (btn) {
        btn.textContent = "Attach photo or screenshot";
        btn.classList.remove("attached");
      }
    }
    
    applyCaptureProject();
    renderGraphs();
  }

  // the capture select remembers the last project you saved to, in
  // localStorage rather than data-keep, so it survives a real page load too
  function updateCaptureSave(sel) {
    var cap = sel.closest(".cap");
    var save = cap && cap.querySelector("[data-capture-save]");
    if (save) { save.disabled = !sel.value; }
  }
  function applyCaptureProject() {
    var saved = load("local", "mahler.capture.project");
    var sels = app.querySelectorAll("[data-capture-select]");
    for (var i = 0; i < sels.length; i++) {
      if (saved) {
        for (var j = 0; j < sels[i].options.length; j++) {
          if (sels[i].options[j].value === saved) { sels[i].value = saved; break; }
        }
      }
      updateCaptureSave(sels[i]);
    }
  }

  function setView(view) {
    root.setAttribute("data-view", view);
    store("session", "mahler.view", view);
    if (view === "history") { markSeen(); }
    return loading(refresh(true));
  }
  function setTab(tab) {
    root.setAttribute("data-tab", tab);
    store("session", "mahler.tab", tab);
    window.scrollTo(0, 0);
    return loading(refresh(true));
  }
  function setProjectScope(project) {
    project = project || "";
    if (project === (root.getAttribute("data-project-scope") || "")) { return; }
    root.setAttribute("data-project-scope", project);
    var view = project ? "overview" : root.getAttribute("data-all-view");
    var tab = project ? "overview" : root.getAttribute("data-all-tab");
    root.setAttribute("data-view", view || "running");
    root.setAttribute("data-tab", tab || "running");
    store("session", "mahler.view", root.getAttribute("data-view"));
    store("session", "mahler.tab", root.getAttribute("data-tab"));
    openRun = openRevert = openBug = openRelease = openProject = null;
    openCapture = false;
    var url = new URL(window.location.href);
    url.search = "";
    if (project) { url.searchParams.set("project", project); }
    window.history.pushState(null, "", url.pathname + url.search + url.hash);
    window.scrollTo(0, 0);
    return loading(refresh(true));
  }
  // The nav highlight and title switch at once; the old section dims until
  // the new one arrives, so a click never looks ignored (mahler#532).
  function loading(promise) {
    var timer = setTimeout(function () { app.setAttribute("aria-busy", "true"); }, 150);
    function done() { clearTimeout(timer); app.removeAttribute("aria-busy"); }
    return promise.then(function (v) { done(); return v; },
      function (err) { done(); throw err; });
  }

  function statsRange() {
    return load("local", "mahler.stats.range") || root.getAttribute("data-stats-range") || "week";
  }

  function capacityMode() {
    var value = load("local", "mahler.capacity.mode");
    return ["capability", "weekly"].indexOf(value) !== -1 ? value : "quota";
  }
  function setCapacityMode(value) {
    value = ["capability", "weekly"].indexOf(value) !== -1 ? value : "quota";
    root.setAttribute("data-capacity-mode", value);
    store("local", "mahler.capacity.mode", value);
  }
  function statsUrl() {
    var value = statsRange();
    if (value.indexOf("custom:") === 0) {
      var bits = value.split(":");
      return "/fragment?range=custom&start=" + encodeURIComponent(bits[1] || "") +
             "&end=" + encodeURIComponent(bits[2] || "") + selectionUrl();
    }
    return "/fragment?range=" + encodeURIComponent(value) + selectionUrl();
  }
  function setRange(value) {
    root.setAttribute("data-stats-range", value);
    store("local", "mahler.stats.range", value);
    refresh(true);
  }

  var lastFragment = null;
  var fragmentBytes = 0;
  var refreshSequence = 0;
  var drafts = {};
  var settingsDraft = null;
  function saveSettingsDraft() {
    var form = app.querySelector("[data-settings-form]");
    if (settingsDirty && form) { settingsDraft = form; }
  }

  // A failed refresh keeps the old fragment, so say in both headers that it is
  // stale and since when (mahler#1108). The next success hides it again.
  var lastUpdated = new Date();
  function noteStale(failed) {
    var notes = app.querySelectorAll("[data-stale-note]");
    var at = ("0" + lastUpdated.getHours()).slice(-2) + ":" + ("0" + lastUpdated.getMinutes()).slice(-2);
    for (var i = 0; i < notes.length; i++) {
      if (failed) { notes[i].textContent = notes[i].getAttribute("data-stale-note").replace("{time}", at); }
      notes[i].hidden = !failed;
    }
  }

  // Projects view (mahler#1533): filter and sort run client-side over server-rendered rows.
  var PROJ_FILTERS = ["early", "unmanaged", "active", "work", "all", "parked"];
  var PROJ_PHASES = ["idea", "prototype", "onboarded", "building", "steady"];
  function projGet(key, dflt) {
    try { return localStorage.getItem("mahler.projects." + key) || dflt; } catch (err) { return dflt; }
  }
  function projSet(key, value) {
    try { localStorage.setItem("mahler.projects." + key, value); } catch (err) { /* ignore */ }
  }
  function projMatch(row, f) {
    var ph = row.getAttribute("data-phase");
    var owner = row.getAttribute("data-owner") || "";
    if (f === "parked") { return owner !== ""; }
    if (owner === "archived") { return false; }
    if (f.indexOf("phase:") === 0) { return ph === f.slice(6); }
    if (f === "early") { return ph === "idea" || ph === "prototype" || ph === "onboarded"; }
    if (f === "unmanaged") { return row.getAttribute("data-managed") === "false"; }
    if (f === "active") { return ph === "building" || ph === "steady"; }
    if (f === "work") { return row.getAttribute("data-work") === "true"; }
    return true;
  }
  function applyProjects() {
    var roots = app.querySelectorAll("[data-projects]");
    if (!roots.length) { return; }
    var f = projGet("filter", "early");
    if (PROJ_FILTERS.indexOf(f) === -1 && !(f.indexOf("phase:") === 0 && PROJ_PHASES.indexOf(f.slice(6)) !== -1)) {
      f = "early";
    }
    var sort = projGet("sort", "phase");
    var mode = projGet("mode", "list");
    if (mode !== "list" && mode !== "incubator") { mode = "list"; }
    var layout = projGet("layout", "list") === "board" ? "board" : "list";
    for (var i = 0; i < roots.length; i++) {
      var root_ = roots[i];
      root_.setAttribute("data-mode", mode);
      root_.setAttribute("data-layout", layout);
      root_.setAttribute("data-filter", f);
      var modeBtns = root_.querySelectorAll("[data-proj-mode]");
      for (var m = 0; m < modeBtns.length; m++) {
        modeBtns[m].classList.toggle("on", modeBtns[m].getAttribute("data-proj-mode") === mode);
      }
      var lays = root_.querySelectorAll("[data-proj-layout]");
      for (var l = 0; l < lays.length; l++) {
        lays[l].classList.toggle("on", lays[l].getAttribute("data-proj-layout") === layout);
      }
      var rows = Array.prototype.slice.call(root_.querySelectorAll("[data-phase][data-name]"));
      rows.forEach(function (r, n) {
        if (!r.hasAttribute("data-order")) { r.setAttribute("data-order", String(n)); }   // server (phase) order
      });
      if (rows.length) {
        var key = function (r) {
          return sort === "phase" ? Number(r.getAttribute("data-order")) :
            sort === "name" ? r.getAttribute("data-name") :
            sort === "open" ? Number(r.getAttribute("data-open")) :
            (r.getAttribute("data-touched") || "");   // ISO stamps sort as text; empty (never) sorts first
        };
        rows.sort(function (a, b) {
          var x = key(a), y = key(b);
          var c = x < y ? -1 : x > y ? 1 : 0;
          return sort === "open" ? -c : c;
        });
        var parent = rows[0].parentNode;
        rows.forEach(function (r) { parent.appendChild(r); });
      }
      rows.forEach(function (r) { r.hidden = !projMatch(r, f); });
      var pills = root_.querySelectorAll("[data-proj-filter]");
      for (var p = 0; p < pills.length; p++) {
        pills[p].classList.toggle("on", pills[p].getAttribute("data-proj-filter") === f);
      }
      var strip = root_.querySelectorAll("[data-proj-phase]");
      for (var q = 0; q < strip.length; q++) {
        strip[q].classList.toggle("on", "phase:" + strip[q].getAttribute("data-proj-phase") === f);
      }
      var sorts = root_.querySelectorAll("[data-proj-sort]");
      for (var t = 0; t < sorts.length; t++) {
        sorts[t].classList.toggle("on", sorts[t].getAttribute("data-proj-sort") === sort);
      }
    }
  }

  function refresh(force) {
    clearRefreshTimer();
    if (document.hidden || (!force && refreshesInFlight)) { return Promise.resolve(); }
    if (settingsDirty && !force && app.querySelector("[data-settings-form]")) {
      scheduleRefresh();
      return Promise.resolve();
    }
    var active = document.activeElement;
    if (!force && active && (active.tagName === "INPUT" || active.tagName === "TEXTAREA") && active.value) {
      scheduleRefresh();
      return Promise.resolve();          // never swap the page out from under typing
    }
    // Clear any error toast on successful refresh
    if (errorToastTimer) { clearTimeout(errorToastTimer); errorToastTimer = null; }
    var toast = document.getElementById("error-toast");
    if (toast) { toast.remove(); }
    var skip = suppressKeep;
    suppressKeep = [];
    var sequence = ++refreshSequence;
    var url = statsUrl();
    refreshesInFlight++;
    return fetch(url, { cache: "no-store" }).then(function (r) {
      if (!r.ok) { throw new Error("refresh " + r.status); }
      return r.text();
    }).then(function (html) {
      if (sequence !== refreshSequence || url !== statsUrl()) { return; }
      lastUpdated = new Date();
      noteStale(false);
      fragmentBytes = new TextEncoder().encode(html).length;
      // Submitted drafts still need clearing even when server state is unchanged.
      if (html === lastFragment && !skip.length) {
        // Reopening an unchanged overlay still needs its visibility restored.
        if (force) { apply(); }
        return;
      }
      var keep = drafts;
      skip.forEach(function (key) { delete keep[key]; });
      var inputs = app.querySelectorAll("[data-keep]");
      for (var i = 0; i < inputs.length; i++) {
        var k = inputs[i].getAttribute("data-keep");
        if (skip.indexOf(k) === -1) { keep[k] = inputs[i].value; }
      }
      // The focused composer wins when the section and overlay share a draft key.
      var focused = document.activeElement;
      if (focused && focused.hasAttribute("data-keep") &&
          skip.indexOf(focused.getAttribute("data-keep")) === -1) {
        keep[focused.getAttribute("data-keep")] = focused.value;
      }
      saveSettingsDraft();
      app.innerHTML = html;
      discardPendingIssueIds(app, keep);
      var form = app.querySelector("[data-settings-form]");
      if (form && settingsDirty && settingsDraft) { form.replaceWith(settingsDraft); }
      lastFragment = html;
      var again = app.querySelectorAll("[data-keep]");
      for (var j = 0; j < again.length; j++) {
        var v = keep[again[j].getAttribute("data-keep")];
        if (v !== undefined) { again[j].value = v; }
      }
      apply();
      noteRevision();
    }).catch(function (err) {
      if (window.console) { console.warn(err); }
      if (sequence === refreshSequence) { noteStale(true); }
    }).finally(function () {
      refreshesInFlight--;
      scheduleRefresh();
    });
  }

  // refresh() swaps only #app, so a server restart can pair new controls with
  // this older script. Say so rather than reload: a reload would drop drafts.
  function noteRevision() {
    var marker = app.querySelector("[data-console-revision]");
    var revision = marker && marker.getAttribute("data-console-revision");
    if (!revision || revision === loadedRevision || document.getElementById("reload-note")) { return; }
    var note = document.createElement("div");
    note.id = "reload-note";
    note.className = "bn";
    note.style.position = "fixed";
    note.style.bottom = "12px";
    note.style.right = "12px";
    note.style.left = "12px";
    note.style.zIndex = "30";
    note.style.maxWidth = "560px";
    note.style.margin = "0 auto";
    note.style.background = "var(--bg)";
    note.innerHTML = '<span class="kind mono">Updated</span><span class="txt">Console updated. ' +
      '<button type="button" data-reload-console>Reload</button></span>';
    document.body.appendChild(note);
  }

  function showErrorToast(message) {
    if (errorToastTimer) { clearTimeout(errorToastTimer); }
    var toast = document.getElementById("error-toast");
    if (toast) { toast.remove(); }
    toast = document.createElement("div");
    toast.id = "error-toast";
    toast.className = "bn bn-bad";
    toast.style.position = "fixed";
    toast.style.top = "12px";
    toast.style.right = "12px";
    toast.style.left = "12px";
    toast.style.zIndex = "30";
    toast.style.maxWidth = "560px";
    toast.style.margin = "0 auto";
    toast.innerHTML = '<span class="kind mono">Action failed</span>' +
                      '<span class="txt">' + message + '</span>';
    document.body.appendChild(toast);
    errorToastTimer = setTimeout(function () {
      if (toast.parentNode) { toast.remove(); }
      errorToastTimer = null;
    }, 5000);
  }

  function showSavedToast(message) {
    var toast = document.getElementById("saved-toast");
    if (toast) { toast.remove(); }
    toast = document.createElement("div");
    toast.id = "saved-toast";
    toast.className = "bn";
    toast.style.position = "fixed";
    toast.style.top = "12px";
    toast.style.right = "12px";
    toast.style.left = "12px";
    toast.style.zIndex = "30";
    toast.style.maxWidth = "560px";
    toast.style.margin = "0 auto";
    toast.style.background = "var(--bg)";
    toast.style.borderColor = "var(--good)";
    toast.innerHTML = '<span class="kind mono t-good">Saved</span><span class="txt">' + e(message) + '</span>';
    document.body.appendChild(toast);
    setTimeout(function () { if (toast.parentNode) { toast.remove(); } }, 4000);
  }

  function post(action, payload) {
    var started = performance.now();
    var reported = false;
    function reportError(message) {
      if (reported || action === "client_log") { return; }
      reported = true;
      // Independent fetch: never await it or recursively report its failures.
      try {
        fetch("/api/client_log", {
          method: "POST",
          headers: { "Content-Type": "application/json", "X-Mahler-Console": "1" },
          body: JSON.stringify({ action: action, error: String(message),
            elapsed_ms: performance.now() - started }),
          keepalive: true,
        }).catch(function () {});
      } catch (ignore) {}
    }
    var controller = new AbortController();
    var timedOut = false;
    var serverConfirmed = false;
    var timeout = setTimeout(function () {
      timedOut = true;
      controller.abort();
    }, POST_TIMEOUT_MS);
    return fetch("/api/" + action, {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-Mahler-Console": "1" },
      body: JSON.stringify(payload || {}),
      signal: controller.signal,
    }).then(function (r) {
      return r.json().catch(function () {
        return { ok: false, error: "The server returned a non-JSON response." };
      });
    }).finally(function () {
      clearTimeout(timeout);
    }).then(function (res) {
      if (!res.ok) {
        reportError(res.error || "The action was refused or failed.");
        if (window.console) { console.warn(action, res.error || "failed"); }
        showErrorToast(res.error || "The action was refused or failed.");
        if (action === "settings" || action === "capture") { return; }
      } else if (action === "end_session") {
        serverConfirmed = true;
        showSavedToast("Session ended — hold lifted.");
      } else if (action === "capture") {
        serverConfirmed = true;
        // Clear every part of the composer on the next restore, but keep the project.
        suppressKeep = ["capture", "capture_att_id", "capture_att_name", "capture_client_id"];
        if (payload && payload.project) { store("local", "mahler.capture.project", payload.project); }
        showSavedToast("Saved to " + payload.project + " — check Backlog to confirm.");
        openCapture = false;
      } else if (action === "cut_release") {
        serverConfirmed = true;
        openRelease = null;
      } else if (action === "settings") {
        serverConfirmed = true;
        settingsDirty = false;
        settingsDraft = null;
        showSavedToast("Settings will apply on the next scheduler tick.");
      } else if (action === "answer" && res.resuming) {
        serverConfirmed = true;
        showSavedToast("Answer posted — resuming.");
      } else {
        serverConfirmed = true;
      }
      return refresh(true);
    }).catch(function (err) {
      if (serverConfirmed) { throw err; }
      reportError(timedOut || (err && err.name === "AbortError") ?
        "Fetch timeout" : (err && err.message) || String(err));
      if (action === "capture") {
        showErrorToast(CAPTURE_TIMEOUT_MESSAGE);
      } else if (timedOut || (err && err.name === "AbortError")) {
        showErrorToast("Didn't hear back — the action may not have completed. Try again.");
      } else {
        showErrorToast("The action failed. Check the connection and try again.");
      }
      throw err;
    });
  }

  // Shared across both layouts, including requests whose refresh is still pending.
  var verdictRequests = Object.create(null);

  function verdictKey(payload) { return payload.project + "#" + payload.number; }

  function numberValue(form, name) {
    var el = form.querySelector('[data-setting="' + name + '"]');
    return el && el.value !== "" ? Number(el.value) : "";
  }

  function settingsPayload(form) {
    var payload = { platforms: [], routing: [], concurrency: { total: 0, by_tier: {} },
      projects: [], scheduler: {} };
    var platforms = form.querySelectorAll("[data-setting-platform]");
    for (var i = 0; i < platforms.length; i++) {
      var row = platforms[i];
      function field(name) { return row.querySelector('[data-platform-field="' + name + '"]'); }
      payload.platforms.push({
        name: row.getAttribute("data-setting-platform"),
        enabled: field("enabled").checked,
        provider: field("provider").value,
        model: field("model").value,
        sort_model: field("sort_model").value,
        build_model: field("build_model").value
      });
    }
    var scopes = form.querySelectorAll("[data-route-scope]");
    for (var s = 0; s < scopes.length; s++) {
      var route = { key: scopes[s].getAttribute("data-route-scope") };
      var roles = scopes[s].querySelectorAll("[data-route-role]");
      for (var r = 0; r < roles.length; r++) {
        var names = [];
        var entries = roles[r].querySelectorAll("[data-route-platform]");
        for (var n = 0; n < entries.length; n++) { names.push(entries[n].getAttribute("data-route-platform")); }
        route[roles[r].getAttribute("data-route-role")] = names;
      }
      payload.routing.push(route);
    }
    payload.concurrency.total = numberValue(form, "concurrency.total");
    for (var tier = 1; tier <= 4; tier++) {
      var cap = numberValue(form, "concurrency.tier." + tier);
      if (cap !== "") { payload.concurrency.by_tier[String(tier)] = cap; }
    }
    var projectInputs = form.querySelectorAll('[data-setting^="project."]');
    for (var p = 0; p < projectInputs.length; p++) {
      payload.projects.push({ name: projectInputs[p].getAttribute("data-setting").slice(8),
        max_parallel: Number(projectInputs[p].value) });
    }
    var schedulerInputs = form.querySelectorAll('[data-setting^="scheduler."]');
    for (var t = 0; t < schedulerInputs.length; t++) {
      payload.scheduler[schedulerInputs[t].getAttribute("data-setting").slice(10)] = Number(schedulerInputs[t].value);
    }
    return payload;
  }

  function routeItem(name) {
    var li = document.createElement("li");
    li.setAttribute("data-route-platform", name);
    var label = document.createElement("span");
    label.className = "mono";
    label.textContent = name;
    li.appendChild(label);
    var buttons = document.createElement("span");
    buttons.className = "route-buttons";
    [["↑", "up", "Move up"], ["↓", "down", "Move down"]].forEach(function (spec) {
      var button = document.createElement("button");
      button.type = "button"; button.className = "btn"; button.textContent = spec[0];
      button.setAttribute("data-route-move", spec[1]); button.setAttribute("aria-label", spec[2]);
      buttons.appendChild(button);
    });
    var remove = document.createElement("button");
    remove.type = "button"; remove.className = "btn btn-bad"; remove.textContent = "Remove";
    remove.setAttribute("data-route-remove", ""); buttons.appendChild(remove);
    li.appendChild(buttons);
    return li;
  }

  function discardPendingIssueIds(container, keep) {
    var pending = container.querySelectorAll("[data-pending-issue][data-key][data-kind]");
    for (var i = 0; i < pending.length; i++) {
      delete keep["atlas_issue:" + pending[i].getAttribute("data-key") + ":" +
        pending[i].getAttribute("data-kind")];
    }
  }

  function markSeen() {
    var c = counts();
    if (c.digest) { post("digest_seen", { upto: c.digest_upto }); }
  }

  function payloadFor(el, act) {
    if (act === "end_session") { return { project: el.getAttribute("data-project") }; }
    if (act === "clear_backoff") {
      return { platforms: (el.getAttribute("data-platforms") || "").split(",").filter(Boolean) };
    }
    if (act === "unhold") {
      var platform = el.getAttribute("data-platform");
      if (platform) { return { platform: platform }; }
      return { platforms: (el.getAttribute("data-platforms") || "").split(",").filter(Boolean) };
    }
    if (act === "set_max_parallel") {
      return { project: el.getAttribute("data-project"), value: Number(el.getAttribute("data-value")) };
    }
    if (act === "pause_project" || act === "resume_project") {
      return { project: el.getAttribute("data-project") };
    }
    if (act === "revert") { return { event: Number(el.getAttribute("data-event")) }; }
    if (act === "uat_fail") {
      var bug = el.closest(".bugov") || el.closest("[data-wrong-field]");
      var ta = bug && bug.querySelector("textarea, input.wrong-in");
      var attachId = bug && bug.querySelector(".attach-id");
      return { project: el.getAttribute("data-project"),
        number: Number(el.getAttribute("data-number")),
        note: ta ? ta.value : "",
        attachment: (attachId && attachId.value) ? attachId.value : null };
    }
    if (act === "cut_release") {
      var ov = el.closest(".releaseov");
      var proj = el.getAttribute("data-project") || (ov ? ov.getAttribute("data-release-detail") : "");
      var verInp = ov ? ov.querySelector(".ver-input") : null;
      var shaInp = ov ? ov.querySelector(".rel-sha") : null;
      var itemsInp = ov ? ov.querySelector(".rel-items") : null;
      var notesPre = ov ? ov.querySelector(".notes-pre") : null;
      var itemNums = (itemsInp && itemsInp.value) ? itemsInp.value.split(",").map(Number).filter(Boolean) : [];
      return {
        project: proj,
        version: verInp ? verInp.value.trim() : "",
        checkpoint_sha: shaInp ? shaInp.value.trim() : "",
        item_numbers: itemNums,
        notes: notesPre ? notesPre.textContent : null
      };
    }
    if (act === "atlas_state") {
      return { key: el.getAttribute("data-key"), state: el.getAttribute("data-state") };
    }
    if (act === "atlas_issue") {
      var box = el.closest(".pissue");
      var key = el.getAttribute("data-key");
      var kind = el.getAttribute("data-kind");
      var title = box.querySelector(".pissue-title").value;
      var text = box.querySelector(".pissue-body").value;
      var clientInput = box.querySelector(".pissue-client");
      var fingerprint = JSON.stringify([key, kind, title, text]);
      var saved;
      try { saved = JSON.parse(clientInput.value); } catch (ignore) { saved = null; }
      var clientId = Array.isArray(saved) && saved[0] === fingerprint &&
        typeof saved[1] === "string" ? saved[1] : "";
      if (!clientId) {
        clientId = "ai-" + Date.now() + "-" + Math.random().toString(36).slice(2);
      }
      clientInput.value = JSON.stringify([fingerprint, clientId]);
      return { key: key, kind: kind, title: title, body: text, client_id: clientId };
    }
    if (act === "atlas_issue_undo") { return { id: Number(el.getAttribute("data-id")) }; }
    if (act === "atlas_state_undo") { return { id: Number(el.getAttribute("data-id")) }; }
    if (act === "attention_undo") { return { id: Number(el.getAttribute("data-id")) }; }
    if (act === "attention") {
      return { project: el.getAttribute("data-project"), number: Number(el.getAttribute("data-number")),
        op: el.getAttribute("data-op"), expect: el.getAttribute("data-expect") };
    }
    if (act === "queue_move") {
      var lane = app.querySelector('[data-backlog-lane="' + el.getAttribute("data-lane") + '"]');
      return { project: el.getAttribute("data-project"), number: Number(el.getAttribute("data-number")),
        direction: el.getAttribute("data-direction"), order: JSON.parse(lane.getAttribute("data-order")) };
    }
    if (act === "answer_undo") { return { id: Number(el.getAttribute("data-id")) }; }
    if (act === "answer") {
      var input = el.parentElement.querySelector("input");
      return { project: el.getAttribute("data-project"), number: Number(el.getAttribute("data-number")),
        text: el.hasAttribute("data-text") ? el.getAttribute("data-text") : (input ? input.value : "") };
    }
    if (act === "digest_seen") { return { upto: Number(el.getAttribute("data-upto")) || 0 }; }
    if (act === "brief_seen") {
      return { project: el.getAttribute("data-project"),
        upto: Number(el.getAttribute("data-upto")) || 0 };
    }
    if (act === "stop_run") { return { run: Number(el.getAttribute("data-run")) }; }
    if (act === "capture") {
      var cap = el.closest(".cap");
      var ta = cap && cap.querySelector(".cap-ta");
      var sel = cap && cap.querySelector("[data-capture-select]");
      var attachId = cap && cap.querySelector(".attach-id");
      var clientId = cap && cap.querySelector(".cap-client-id");
      if (clientId && !clientId.value) {
        clientId.value = window.crypto && window.crypto.randomUUID ? window.crypto.randomUUID() :
          String(Date.now()) + "-" + Math.random().toString(16).slice(2);
      }
      return { text: ta ? ta.value : "", project: sel ? sel.value : "",
        attachment: (attachId && attachId.value) ? attachId.value : null,
        client_id: clientId ? clientId.value : "" };
    }
    // Actions newer than this script still reach the server with their data-* fields.
    var payload = {};
    for (var a = 0; a < el.attributes.length; a++) {
      var attr = el.attributes[a];
      if (attr.name.indexOf("data-") === 0 && attr.name !== "data-act") {
        payload[attr.name.slice(5)] = attr.value;
      }
    }
    return payload;
  }

  // a needs-you ping deep-links here: #needs/<project>/<n> lands the console on
  // that item in Triage (phone) / Needs you (desktop), no animation (mahler#257)
  function applyHash() {
    var m = /^#needs\/([^/]+)\/(\d+)$/.exec(location.hash || "");
    if (!m) { return; }
    var ref = m[1] + "#" + m[2];
    root.setAttribute("data-view", "needs");
    store("session", "mahler.view", "needs");
    root.setAttribute("data-tab", "needs");
    store("session", "mahler.tab", "needs");
    refresh(true).then(function () {
    var el = app.querySelector('[data-need="' + ref.replace(/"/g, "") + '"]');
    if (el) { el.scrollIntoView({ behavior: "auto", block: "nearest" }); }
    history.replaceState(null, "", location.pathname + location.search);
    });
    return true;
  }

  document.addEventListener("click", function (ev) {
    if (ev.target.closest("[data-reload-console]")) { window.location.reload(); }
  });

  document.addEventListener("click", function (ev) {
    var el = ev.target.closest("button, a, [data-open-project]");
    if (!el || !app.contains(el)) { return; }
    if (el.hasAttribute("data-theme-cycle")) {
      var cur = root.getAttribute("data-theme") || "auto";
      var next = THEMES[(THEMES.indexOf(cur) + 1) % THEMES.length];
      root.setAttribute("data-theme", next);
      store("local", "mahler.theme", next);
      apply();
      return;
    }
    if (el.hasAttribute("data-backlog-filter")) {
      var selectedProject = el.getAttribute("data-backlog-filter");
      backlogFilter = backlogFilter === selectedProject ? "" : selectedProject;
      applyBacklogFilter();
      return;
    }
    if (el.hasAttribute("data-go")) {
      var group = el.getAttribute("data-open-group");
      if (group) {
        var g = openGroups(); g[group] = true;
        store("local", "mahler.open", JSON.stringify(g));
      }
      // phone content follows data-tab, desktop follows data-view
      (layout === "phone" ? setTab : setView)(el.getAttribute("data-go")).then(function () {
      if (group) {
        var target = app.querySelector('.dk [data-group="' + group.replace(/"/g, "") + '"]');
        if (target) { target.scrollIntoView(); }
      }
      });
      return;
    }
    if (el.hasAttribute("data-tab-go")) { setTab(el.getAttribute("data-tab-go")); return; }
    if (el.hasAttribute("data-capacity-mode")) {
      setCapacityMode(el.getAttribute("data-capacity-mode"));
      return;
    }
    if (el.hasAttribute("data-route-move")) {
      var item = el.closest("[data-route-platform]");
      if (item && el.getAttribute("data-route-move") === "up" && item.previousElementSibling) {
        item.parentNode.insertBefore(item, item.previousElementSibling);
      } else if (item && el.getAttribute("data-route-move") === "down" && item.nextElementSibling) {
        item.parentNode.insertBefore(item.nextElementSibling, item);
      }
      settingsDirty = true;
      return;
    }
    if (el.hasAttribute("data-route-remove")) {
      var removeItem = el.closest("[data-route-platform]");
      if (removeItem) { removeItem.remove(); settingsDirty = true; }
      return;
    }
    if (el.hasAttribute("data-route-add")) {
      var role = el.closest("[data-route-role]");
      var select = role && role.querySelector(".route-add select");
      var list = role && role.querySelector(".route-list");
      var exists = false;
      var current = list ? list.querySelectorAll("[data-route-platform]") : [];
      for (var ci = 0; ci < current.length; ci++) {
        if (current[ci].getAttribute("data-route-platform") === select.value) { exists = true; }
      }
      if (select && list && !exists) {
        list.appendChild(routeItem(select.value)); settingsDirty = true;
      }
      return;
    }
    if (el.hasAttribute("data-stats-range")) {
      setRange(el.getAttribute("data-stats-range"));
      return;
    }
    if (el.hasAttribute("data-stats-custom")) {
      var controls = el.closest(".stats-controls");
      var start = controls && controls.querySelector("[data-stats-start]");
      var end = controls && controls.querySelector("[data-stats-end]");
      if (start && end && start.value && end.value && start.value <= end.value) {
        setRange("custom:" + start.value + ":" + end.value);
      }
      return;
    }
    if (el.hasAttribute("data-toggle")) {
      var name = "data-" + el.getAttribute("data-toggle");
      if (root.getAttribute(name) === "open") { root.removeAttribute(name); }
      else { root.setAttribute(name, "open"); }
      syncWhy();
      renderGraphs();
      return;
    }
    if (el.hasAttribute("data-toggle-group")) {
      var key = el.getAttribute("data-toggle-group");
      var gs = openGroups(); gs[key] = !gs[key];
      store("local", "mahler.open", JSON.stringify(gs));
      apply();
      return;
    }
    if (el.hasAttribute("data-open-revert")) {
      openRevert = el.getAttribute("data-open-revert"); refresh(true).then(function () {
      var keep = app.querySelector('.revertov.show [data-close-revert]');
      if (keep) { keep.focus(); }
      });
      return;
    }
    if (el.hasAttribute("data-close-revert")) { openRevert = null; apply(); return; }
    if (el.hasAttribute("data-small-toggle")) { smallOpen = !smallOpen; syncBuilt(); return; }
    if (el.hasAttribute("data-wrong")) {
      var wref = el.getAttribute("data-wrong");
      wrongOpen[wref] = !wrongOpen[wref]; syncBuilt();
      var wf = app.querySelector('[data-wrong-field="' + wref + '"] input');
      if (wrongOpen[wref] && wf) { wf.focus(); }
      return;
    }
    if (el.hasAttribute("data-open-bug")) {
      openBug = el.getAttribute("data-open-bug"); refresh(true).then(function () {
      var sheet = app.querySelector('.bugov.show textarea');
      if (sheet) { sheet.focus(); }
      });
      return;
    }
    if (el.hasAttribute("data-close-bug")) { openBug = null; apply(); return; }
    if (el.hasAttribute("data-proj-mode")) { projSet("mode", el.getAttribute("data-proj-mode")); applyProjects(); return; }
    if (el.hasAttribute("data-proj-layout")) { projSet("layout", el.getAttribute("data-proj-layout")); applyProjects(); return; }
    if (el.hasAttribute("data-proj-filter")) { projSet("filter", el.getAttribute("data-proj-filter")); applyProjects(); return; }
    if (el.hasAttribute("data-proj-phase")) { projSet("filter", "phase:" + el.getAttribute("data-proj-phase")); applyProjects(); return; }
    if (el.hasAttribute("data-proj-sort")) {
      var ps = el.getAttribute("data-proj-sort");
      projSet("sort", projGet("sort", "phase") === ps ? "phase" : ps);   // a second click returns to phase order
      applyProjects(); return;
    }
    if (el.hasAttribute("data-open-project")) { openProject = el.getAttribute("data-open-project"); refresh(true); return; }
    if (el.hasAttribute("data-close-project")) { openProject = null; apply(); return; }
    if (el.hasAttribute("data-open-run")) { openRun = el.getAttribute("data-open-run"); refresh(true); return; }
    if (el.hasAttribute("data-close-run")) { openRun = null; apply(); return; }
    if (el.hasAttribute("data-open-capture")) {
      openCapture = true; refresh(true).then(function () {
      var ta = app.querySelector('.captureov.show textarea');
      if (ta) { ta.focus(); }
      });
      return;
    }
    if (el.hasAttribute("data-close-capture")) { openCapture = false; apply(); return; }
    if (el.hasAttribute("data-open-release")) {
      openRelease = el.getAttribute("data-open-release"); refresh(true).then(function () {
      var verInp = app.querySelector('.releaseov.show .ver-input');
      if (verInp) { verInp.focus(); }
      });
      return;
    }
    if (el.hasAttribute("data-close-release")) { openRelease = null; apply(); return; }
    if (el.hasAttribute("data-set-ver")) {
      var v = el.getAttribute("data-set-ver");
      var overlay = el.closest(".releaseov");
      if (overlay && v) {
        var inp = overlay.querySelector(".ver-input");
        if (inp) { inp.value = v; }
        var disp = overlay.querySelector(".sel-ver-display");
        if (disp) { disp.textContent = "v" + v; }
        var btnTxt = overlay.querySelector(".sel-ver-btn-txt");
        if (btnTxt) { btnTxt.textContent = v; }
      }
      return;
    }
    if (el.hasAttribute("data-attach")) {
      var wrap = el.closest(".attach-wrap");
      if (wrap) {
        var input = wrap.querySelector(".attach-in");
        if (input) { input.click(); }
      }
      return;
    }
    if (el.hasAttribute("data-act")) {
      var act = el.getAttribute("data-act");
      var verdict = act === "uat_fail";
      if (el.hasAttribute("data-confirm") && !window.confirm(el.getAttribute("data-confirm"))) { return; }
      var payload = payloadFor(el, act);
      if (act === "priority_boost_start" && el.hasAttribute("data-active-project")) {
        payload.active_project = el.getAttribute("data-active-project");
      }
      if (act === "priority_boost_start" && payload.active_project &&
          payload.active_project !== payload.project) {
        if (!window.confirm("Replace the active priority boost for " + payload.active_project +
            " with " + payload.project + "? Only one project can be prioritized at a time.")) {
          return;
        }
        payload.confirm_replace = true;
      }
      var key = verdict ? verdictKey(payload) : null;
      if (verdict && verdictRequests[key]) { return; }
      if (verdict) { verdictRequests[key] = true; }
      el.disabled = true;
      if (act === "digest_seen") { root.removeAttribute("data-digest"); }
      post(act, payload).catch(function (err) { if (window.console) { console.warn(err); } })
        .finally(function () { if (verdict) { delete verdictRequests[key]; } el.disabled = false; });
    }
  });

  function uploadAttachment(file, wrap) {
    var btn = wrap.querySelector(".attach-btn");
    var idIn = wrap.querySelector(".attach-id");
    var nameIn = wrap.querySelector(".attach-name");

    btn.textContent = "Uploading...";
    btn.disabled = true;

    var reader = new FileReader();
    reader.onload = function(e) {
      var dataUrl = e.target.result;
      var b64 = dataUrl.split(",")[1];
      var controller = new AbortController();
      var timedOut = false;
      var timeout = setTimeout(function () {
        timedOut = true;
        controller.abort();
      }, POST_TIMEOUT_MS);

      fetch("/api/attach", {
        method: "POST",
        headers: { "Content-Type": "application/json", "X-Mahler-Console": "1" },
        body: JSON.stringify({ name: file.name, type: file.type || "application/octet-stream", data: b64 }),
        signal: controller.signal,
      }).then(function(r) { return r.json(); }).then(function(res) {
        if (!res.ok) {
          showErrorToast(res.error || "Failed to attach file.");
          btn.textContent = "Attach photo or screenshot";
          btn.classList.remove("attached");
          idIn.value = "";
          nameIn.value = "";
        } else {
          idIn.value = res.id;
          nameIn.value = res.name;
          btn.textContent = res.name + " ✓";
          btn.classList.add("attached");
        }
      }).catch(function(err) {
        if (timedOut || (err && err.name === "AbortError")) {
          showErrorToast("Didn't hear back — the attachment wasn't confirmed. Try attaching it again.");
        } else {
          showErrorToast("Failed to attach file.");
        }
        btn.textContent = "Attach photo or screenshot";
        btn.classList.remove("attached");
        idIn.value = "";
        nameIn.value = "";
      }).finally(function() {
        clearTimeout(timeout);
        btn.disabled = false;
      });
    };
    reader.readAsDataURL(file);
  }

  document.addEventListener("change", function (ev) {
    var el = ev.target;
    var scope = el && el.closest && el.closest("[data-project-scope-switcher]");
    if (scope && app.contains(scope)) { setProjectScope(scope.value); }
    if (el && el.closest && el.closest("[data-settings-form]")) { settingsDirty = true; }
    if (el && el.hasAttribute && el.hasAttribute("data-capture-select")) { updateCaptureSave(el); }
    if (el && el.classList && el.classList.contains("attach-in") && el.files && el.files.length > 0) {
      var file = el.files[0];
      var wrap = el.closest(".attach-wrap");
      uploadAttachment(file, wrap);
      el.value = "";
    }
  });

  document.addEventListener("paste", function (ev) {
    var capture = ev.target && ev.target.closest && ev.target.closest("[data-backlog-add]");
    if (!capture && openCapture) { capture = app.querySelector(".captureov.show"); }
    if (!capture) { return; }
    var items = ev.clipboardData && ev.clipboardData.items;
    if (!items || !items.length) { return; }
    var lastImage = null;
    for (var i = 0; i < items.length; i++) {
      if (items[i].type.indexOf("image/") === 0) { lastImage = items[i]; }
    }
    if (!lastImage) { return; }
    ev.preventDefault();
    var blob = lastImage.getAsFile();
    if (!blob) { return; }
    var mime = blob.type || lastImage.type;
    var ext = mime.replace(/^image\//, "");
    if (ext === "jpeg") { ext = "jpg"; }
    var file = new File([blob], "paste." + ext, { type: mime });
    var wrap = capture.querySelector(".attach-wrap");
    if (wrap) { uploadAttachment(file, wrap); }
  });

  document.addEventListener("dragover", function (ev) {
    var capture = ev.target && ev.target.closest && ev.target.closest("[data-backlog-add], .captureov");
    if (capture && ev.dataTransfer && ev.dataTransfer.types &&
        Array.from(ev.dataTransfer.types).indexOf("Files") !== -1) { ev.preventDefault(); }
  });

  document.addEventListener("drop", function (ev) {
    var capture = ev.target && ev.target.closest && ev.target.closest("[data-backlog-add], .captureov");
    if (!capture || !ev.dataTransfer || !ev.dataTransfer.files.length) { return; }
    ev.preventDefault();
    var wrap = capture.querySelector(".attach-wrap");
    if (wrap) { uploadAttachment(ev.dataTransfer.files[0], wrap); }
  });

  document.addEventListener("input", function (ev) {
    var el = ev.target;
    if (el && el.closest && el.closest("[data-settings-form]")) { settingsDirty = true; }
    if (el && el.classList && el.classList.contains("ver-input")) {
      var ov = el.closest(".releaseov");
      if (ov) {
        var val = el.value.trim();
        var disp = ov.querySelector(".sel-ver-display");
        if (disp) { disp.textContent = "v" + val; }
        var btnTxt = ov.querySelector(".sel-ver-btn-txt");
        if (btnTxt) { btnTxt.textContent = val; }
      }
    }
  });

  // Remember expanded details across navigation and fragment swaps.
  document.addEventListener("toggle", function (ev) {
    var detail = ev.target;
    if (!detail || !detail.hasAttribute || !detail.hasAttribute("data-need-details")) { return; }
    var key = detail.getAttribute("data-need-details");
    var open = openNeedDetails();
    var at = open.indexOf(key);
    if (detail.open && at === -1) { open.push(key); }
    if (!detail.open && at !== -1) { open.splice(at, 1); }
    store("session", "mahler.needDetails", JSON.stringify(open));
    var twins = app.querySelectorAll('details[data-need-details="' + key.replace(/"/g, "") + '"]');
    for (var i = 0; i < twins.length; i++) {
      if (twins[i] !== detail) { twins[i].open = detail.open; }
    }
  }, true);

  document.addEventListener("submit", function (ev) {
    var form = ev.target.closest && ev.target.closest("[data-settings-form]");
    if (!form) { return; }
    ev.preventDefault();
    if (!form.reportValidity()) { return; }
    var button = form.querySelector('[type="submit"]');
    if (button) { button.disabled = true; }
    post("settings", settingsPayload(form)).catch(function (err) {
      if (window.console) { console.warn(err); }
      showErrorToast("Settings could not be saved.");
    }).finally(function () { if (button) { button.disabled = false; } });
  });

  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && openRevert) { openRevert = null; apply(); }
    if (ev.key === "Escape" && openBug) { openBug = null; apply(); }
    if (ev.key === "Escape" && openProject) { openProject = null; apply(); }
    if (ev.key === "Escape" && openRun) { openRun = null; apply(); }
    if (ev.key === "Escape" && openCapture) { openCapture = false; apply(); }
    if (ev.key === "Escape" && openRelease) { openRelease = null; apply(); }
  });
  document.addEventListener("visibilitychange", function () {
    if (document.hidden) { clearRefreshTimer(); }
    else { refresh(); }
  });

  try {
    var longTasks = new PerformanceObserver(function (list) {
      list.getEntries().forEach(function (entry) {
        if (entry.duration < 1000) { return; }
        try {
          fetch("/api/client_log", {
            method: "POST",
            headers: { "Content-Type": "application/json", "X-Mahler-Console": "1" },
            body: JSON.stringify({
              kind: "longtask", duration_ms: entry.duration, layout: layout,
              view: root.getAttribute(layout === "phone" ? "data-tab" : "data-view"),
              elements: app.querySelectorAll("*").length, fragment_bytes: fragmentBytes,
              heap_bytes: performance.memory ? performance.memory.usedJSHeapSize : null,
              minutes_since_load: performance.now() / 60000
            }), keepalive: true
          }).catch(function () {});
        } catch (ignore) {}
      });
    });
    longTasks.observe({type: "longtask", buffered: true});
  } catch (ignore) {}

  // a stored view or tab this page no longer has falls back to the landing one
  // (the six jobs + More; the six More screens stay reachable) (mahler#2048)
  var PROJECT_SECTIONS = ["overview", "needs", "backlog", "releases", "stats", "history"];
  var ALL_VIEWS = ["running", "needs", "capacity", "bottlenecks", "backlog", "built", "more",
    "projects", "releases", "stats", "models", "history", "settings", "capture", "test"];
  var ALL_TABS = ["running", "needs", "capacity", "bottlenecks", "backlog", "built", "more",
    "projects", "releases", "stats", "models", "history", "settings"];
  function normalizeSelection() {
    var scope = root.getAttribute("data-project-scope") || "";
    var views = scope ? PROJECT_SECTIONS : ALL_VIEWS;
    var tabs = scope ? PROJECT_SECTIONS : ALL_TABS;
    var fallback = scope ? "overview" : "running";
    if (!views.includes(root.getAttribute("data-view"))) { root.setAttribute("data-view", fallback); }
    if (!tabs.includes(root.getAttribute("data-tab"))) { root.setAttribute("data-tab", fallback); }
  }
  normalizeSelection();
  if (root.getAttribute("data-view") === "history") { markSeen(); }
  apply();
  if (!applyHash()) { refresh(true); }
  window.addEventListener("hashchange", applyHash);
})();

// Persistent discussion controller. Only server-rendered transcript fragments use HTML.
function initDiscussion() {
  'use strict';
  const dialog = document.getElementById('discussion');
  if (!dialog) return;
  const el = name => document.getElementById('discussion-' + name);
  const draft = el('draft'), project = el('project'), transcript = el('transcript');
  let saved = {}, key = '', current = null, busy = false, timer = null, generation = 0;
  let readSequence = 0;
  let cursor = 0, pending = false, failure = null, turn = null, readFailed = false;
  try { saved = JSON.parse(sessionStorage.getItem('mahler.discussions') || '{}'); } catch (_) {}
  function persist() {
    if (!current) return;
    current.draft = draft.value;
    current.project = project.value;
    current.scroll = transcript.scrollTop;
    saved[key] = current;
    if (!current.number && current.project) saved['capture:' + current.project] = current;
    try { sessionStorage.setItem('mahler.discussions', JSON.stringify(saved)); } catch (_) {}
  }
  function controls() {
    project.disabled = !!(current && (current.session || current.number || current.job)) || busy;
    el('send').disabled = busy || pending || !navigator.onLine || !project.value || !draft.value.trim() || !!(current && current.job);
    el('retry').hidden = !(failure && failure.retryable) && !(current && current.job);
    el('retry').disabled = busy || (pending && !readFailed) || !navigator.onLine;
    el('new').disabled = busy;
  }
  async function request(method, body) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 20000);
    try {
      const response = await fetch('/api/chat' + (method === 'GET' ? '?' + new URLSearchParams(body) : ''), {
        method, cache: 'no-store', signal: controller.signal,
        headers: {'X-Mahler-Console': '1', 'Content-Type': 'application/json'},
        body: method === 'POST' ? JSON.stringify(body) : undefined
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'Discussion unavailable');
      return data;
    } finally { clearTimeout(timeout); }
  }
  function display(data) {
    const bottom = transcript.scrollHeight - transcript.scrollTop - transcript.clientHeight < 60;
    if (data.html) {
      transcript.insertAdjacentHTML('beforeend', data.html);
      if (bottom) transcript.scrollTop = transcript.scrollHeight;
      else el('new-reply').hidden = false;
    }
    cursor = data.after;
    pending = data.pending; failure = data.error; turn = data.turn_id; readFailed = false;
    if (!pending && !failure && current.sent !== undefined && draft.value === current.sent) {
      draft.value = ''; delete current.sent;
    }
    el('context').textContent = data.context;
    el('account').textContent = 'Funding account: ' + data.account;
    const elapsed = data.accepted_at ? Math.max(0, Math.floor((Date.now() - Date.parse(data.accepted_at)) / 1000)) : 0;
    el('status').textContent = pending ? 'Thinking… ' + elapsed + 's · Up to 2 minutes' : (turn ? 'Reply received' : 'Ready');
    const messages = {timeout: 'No reply within 2 minutes. Your message is saved.',
      worker_lost: 'Discussion worker restarted. Your message is saved.',
      gateway_restarted: 'Gateway restarted. Your message is saved.',
      quota_unavailable: 'Discussion quota is unavailable. Your draft is saved.'};
    el('error').textContent = failure ? (messages[failure.code] || failure.message) : '';
    controls(); persist();
  }
  async function poll() {
    clearTimeout(timer);
    if (!dialog.open || !current || !current.session) return;
    const version = generation, sequence = ++readSequence;
    try {
      const data = await request('GET', {project: current.project, session_id: current.session, after: cursor});
      if (version !== generation || sequence !== readSequence || !dialog.open) return;
      display(data);
      if (data.more || data.pending) timer = setTimeout(poll, data.more ? 0 : 2000);
    } catch (error) {
      if (version !== generation || sequence !== readSequence) return;
      el('error').textContent = 'Discussion unavailable. Your draft is saved. ' + error.message;
      readFailed = true; failure = {retryable: true}; controls();
    }
  }
  async function send(retry) {
    if (!current || busy || pending || !navigator.onLine) return;
    if (!current.job && !retry && (!project.value || !draft.value.trim() || Array.from(draft.value).length > 8000)) {
      el('error').textContent = 'Choose a project and enter 1–8000 characters.'; return;
    }
    busy = true; controls();
    try {
      // Save the exact request before transmission. An explicit retry after a lost
      // response reuses it, so both start and send are durably idempotent.
      if (!current.job) current.job = {op: retry ? 'retry' : 'send', request_id: crypto.randomUUID(),
        text: draft.value, retry_of: retry ? turn : undefined};
      persist();
      if (!current.session) {
        current.start = current.start || crypto.randomUUID(); persist();
        const started = await request('POST', {op: 'start', project: current.project,
          number: current.number, request_id: current.start});
        current.session = started.session_id; persist();
      }
      await request('POST', {...current.job, project: current.project, number: current.number, session_id: current.session});
      // Draft remains in local storage while pending/error; it clears on a successful reply.
      current.sent = current.job.text;
      current.job = null; pending = true; failure = null; persist();
      await poll();
    } catch (error) {
      el('error').textContent = 'Could not confirm this turn. Your message is saved. Try again to reconcile. ' + error.message;
    } finally { busy = false; controls(); persist(); }
  }
  function select(nextKey, number, selectedProject, text, title, restore, fresh) {
    persist(); clearTimeout(timer); generation++;
    key = nextKey;
    if (fresh) delete saved[key];
    current = saved[key] || {project: selectedProject || '', number: number || null, draft: text || ''};
    project.value = current.project; draft.value = current.draft;
    cursor = 0; pending = false; failure = null; turn = null;
    transcript.innerHTML = ''; el('new-reply').hidden = true;
    el('context').textContent = title || (number ? selectedProject + '#' + number : 'Capture a new issue');
    el('error').textContent = ''; el('status').textContent = 'Ready';
    el('account').textContent = 'Funding account: ' + ((project.selectedOptions[0] || {}).dataset || {}).account;
    controls();
    if (!restore) { dialog.showModal(); (project.value ? draft : project).focus(); }
    if (dialog.open) poll();
    persist();
  }
  document.addEventListener('click', event => {
    const button = event.target.closest('[data-discuss]');
    if (!button || busy) return;
    const number = Number(button.dataset.number) || null;
    const cap = button.closest('.cap, .box');
    const selected = button.dataset.project || (cap && cap.querySelector('[data-capture-select]') || {}).value || '';
    const text = cap && cap.querySelector('.cap-ta');
    select(number ? selected + '#' + number : 'capture:' + selected, number, selected, text && text.value, button.dataset.context || button.dataset.title);
  });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    clearTimeout(timer); generation++; persist();
    // A fragment refresh may have replaced the native dialog's original invoker.
    if (document.activeElement === document.body || dialog.contains(document.activeElement)) {
      const invoker = Array.from(document.querySelectorAll('[data-discuss]')).find(button =>
        current.number ? button.dataset.project === current.project && Number(button.dataset.number) === current.number : !button.dataset.number);
      if (invoker) invoker.focus();
    }
  });
  draft.addEventListener('input', () => { persist(); controls(); });
  draft.addEventListener('keydown', event => {
    if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); send(false); }
  });
  project.addEventListener('change', () => {
    persist();
    el('account').textContent = 'Funding account: ' + ((project.selectedOptions[0] || {}).dataset || {}).account;
    controls();
  });
  el('send').addEventListener('click', () => send(false));
  el('retry').addEventListener('click', () => {
    if (current.job) send(false);
    else if (!readFailed && failure && turn) send(true);
    else poll();
  });
  el('new').addEventListener('click', () => {
    select('capture:', null, '', '', 'Capture a new issue', false, true);
  });
  el('new-reply').addEventListener('click', () => { transcript.scrollTop = transcript.scrollHeight; el('new-reply').hidden = true; });
  transcript.addEventListener('scroll', persist);
  window.addEventListener('offline', () => { el('error').textContent = 'Offline. Your draft is saved.'; controls(); });
  window.addEventListener('online', () => { controls(); poll(); });
  // Reloads keep sessions/drafts, but do not reopen a modal or steal focus.
  return {select, send, poll};
}
initDiscussion();
