/* acki viewer front end. Stored text is untrusted: it is only ever placed with textContent or as
   plain-text graph labels. Decisions are made server-side; this file only calls the API. */
(function () {
  "use strict";

  var csrf = document.querySelector('meta[name="acki-csrf"]').content;
  var state = {
    project: document.querySelector('meta[name="acki-project"]').content || "",
    filter: "pending", history: false, type: "", selected: null, data: null, kind: null,
  };
  var cy = null;

  var STATUS_COLOR = { unverified: "#cfd8dc", supported: "#81c784", validated: "#2e7d32", rejected: "#e0e0e0", superseded: "#e0e0e0" };
  var SHAPES = { Decision: "round-rectangle", Evidence: "diamond", Alternative: "hexagon", Entity: "ellipse",
    Observation: "rectangle", Artifact: "tag", Task: "round-tag", Session: "barrel" };
  var INACTIVE = ["rejected", "superseded"];

  function $(id) { return document.getElementById(id); }
  function clear(node) { while (node.firstChild) { node.removeChild(node.firstChild); } }
  function el(tag, opts, kids) {
    var node = document.createElement(tag);
    opts = opts || {};
    if (opts.cls) { node.className = opts.cls; }
    if (opts.text !== undefined) { node.textContent = String(opts.text); }
    if (opts.type) { node.type = opts.type; }
    if (opts.value !== undefined) { node.value = opts.value; }
    if (opts.disabled) { node.disabled = true; }
    if (opts.onclick) { node.addEventListener("click", opts.onclick); }
    (kids || []).forEach(function (k) { if (k) { node.appendChild(k); } });
    return node;
  }
  function badge(text, cls) { return el("span", { cls: "badge" + (cls ? " " + cls : ""), text: text }); }

  function notice(text) {
    var n = $("notice");
    n.textContent = text || "";
    n.className = text ? "show" : "";
  }
  function fail(err) { notice(err && err.message ? err.message : "something went wrong"); }

  function getJson(path, params) {
    var qs = new URLSearchParams(params || {});
    return fetch(path + "?" + qs.toString(), { credentials: "same-origin", headers: { Accept: "application/json" } })
      .then(function (res) {
        return res.json().catch(function () { return {}; }).then(function (body) {
          if (!res.ok) { throw new Error(body.message || body.error || "request failed (" + res.status + ")"); }
          return body;
        });
      });
  }
  function postJson(path, payload) {
    var body = Object.assign({ project: state.project }, payload || {});
    return fetch(path, {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json", "X-Acki-CSRF": csrf }, body: JSON.stringify(body),
    }).then(function (res) {
      return res.json().catch(function () { return {}; }).then(function (b) {
        return { ok: res.ok, message: b.message || b.error || String(res.status) };
      });
    });
  }

  /* ---- graph ---- */
  function nodeLabel(n) {
    var t = n.title.length > 38 ? n.title.slice(0, 37) + "…" : n.title;
    var c = typeof n.confidence === "number" ? " · " + Math.round(n.confidence * 100) + "%" : "";
    return (n.needs_human ? "⚑ " : "") + t + (n.status === "validated" ? " ✓" : "") + c;
  }

  function confidenceText(c) {
    return typeof c === "number" ? "AI review confidence: " + Math.round(c * 100) + "%" : "AI review confidence: not scored yet";
  }

  function initCy() {
    cy = cytoscape({
      container: $("cy"), elements: [], wheelSensitivity: 0.3,
      style: [
        { selector: "node", style: { label: "data(label)", "background-color": "data(color)", shape: "data(shape)",
          "border-width": 2, "border-color": "#555", "border-style": "solid", "font-size": 10, "text-wrap": "wrap",
          "text-max-width": 110, "text-valign": "bottom", "text-margin-y": 4, width: 34, height: 30 } },
        { selector: "node[?pending]", style: { "border-style": "dashed" } },
        { selector: "node[status = 'validated']", style: { "border-width": 5 } },
        { selector: "node[?needs_human]", style: { "border-color": "#cf222e", "border-width": 4 } },
        { selector: "node[status = 'rejected'], node[status = 'superseded']", style: { opacity: 0.55 } },
        { selector: "edge", style: { width: 1.5, "line-color": "#8c959f", "target-arrow-color": "#8c959f",
          "target-arrow-shape": "triangle", "curve-style": "bezier", label: "data(type)", "font-size": 8,
          "text-rotation": "autorotate", color: "#57606a" } },
        { selector: "edge[?pending]", style: { "line-style": "dashed" } },
        { selector: "edge[status = 'rejected']", style: { opacity: 0.4 } },
        { selector: ".faded", style: { opacity: 0.12 } },
        { selector: ".hl", style: { "border-color": "#bf8700", "line-color": "#bf8700", "target-arrow-color": "#bf8700", width: 3 } },
        { selector: "node.hl", style: { "border-width": 5, width: 34 } },
        { selector: ".match", style: { "overlay-color": "#0969da", "overlay-opacity": 0.25, "overlay-padding": 8 } },
        { selector: ":selected", style: { "overlay-color": "#0969da", "overlay-opacity": 0.2, "overlay-padding": 8 } },
      ],
    });
    cy.on("tap", "node", function (ev) { selectRecord(ev.target.id()); });
    cy.on("tap", "edge", function (ev) { selectEdge(ev.target.id()); });
    cy.on("tap", function (ev) { if (ev.target === cy) { state.selected = null; state.kind = null; showEmpty(); } });
  }

  function layout(keep) {
    // keep=true: existing nodes stay where they are (cose starts from current positions)
    cy.layout({ name: "cose", animate: false, nodeDimensionsIncludeLabels: true, randomize: !keep, fit: !keep }).run();
  }

  function loadGraph() {
    if (!state.project) { notice("No project yet: run `acki ingest`, then press Refresh."); return Promise.resolve(); }
    return getJson("/api/graph", { project: state.project, filter: state.filter, history: state.history ? "1" : "0" })
      .then(function (data) {
        state.data = data;
        fillTypes(data.nodes);
        var nodes = data.nodes.filter(function (n) { return !state.type || n.type === state.type; });
        var shown = {};
        nodes.forEach(function (n) { shown[n.id] = true; });
        var els = nodes.map(function (n) {
          return { group: "nodes", data: { id: n.id, label: nodeLabel(n), color: STATUS_COLOR[n.status] || "#cfd8dc",
            shape: SHAPES[n.type] || "ellipse", status: n.status, pending: n.pending, needs_human: n.needs_human } };
        });
        data.edges.forEach(function (e) {
          if (shown[e.src] && shown[e.dst]) {
            els.push({ group: "edges", data: { id: e.id, source: e.src, target: e.dst, type: e.type, status: e.status, pending: e.pending } });
          }
        });
        var sameView = state.viewKey === state.project + "|" + state.filter + "|" + state.history + "|" + state.type;
        var old = {};
        if (sameView) { cy.nodes().forEach(function (n) { old[n.id()] = { x: n.position("x"), y: n.position("y") }; }); }
        cy.elements().remove();
        cy.add(els);
        var known = 0, fresh = 0;
        cy.nodes().forEach(function (n) {
          if (old[n.id()]) { n.position(old[n.id()]); known++; } else { fresh++; }
        });
        state.viewKey = state.project + "|" + state.filter + "|" + state.history + "|" + state.type;
        if (!known) { layout(false); } else if (fresh) { layout(true); }
        $("counts").textContent = "Pending: " + data.pending_records + " records, " + data.pending_relationships + " relationships";
        notice(data.truncated ? "Showing " + data.shown_nodes + " of " + data.total_nodes + " records; narrow with the filters or search." : "");
        if (data.nodes.length === 0) { notice(state.filter === "pending" ? "Nothing is pending. Switch Show to \"all\" to see the whole graph." : "This project has no records yet."); }
      });
  }

  function fillTypes(nodes) {
    var sel = $("type");
    var seen = {};
    nodes.forEach(function (n) { seen[n.type] = true; });
    var keep = sel.value;
    clear(sel);
    sel.appendChild(el("option", { value: "", text: "all types" }));
    Object.keys(seen).sort().forEach(function (t) { sel.appendChild(el("option", { value: t, text: t })); });
    sel.value = seen[keep] ? keep : "";
    state.type = sel.value;
  }

  function loadProjects() {
    return getJson("/api/projects").then(function (list) {
      var sel = $("project");
      clear(sel);
      list.forEach(function (p) {
        sel.appendChild(el("option", { value: p.project_id,
          text: p.name + " — " + p.pending_records + " records, " + p.pending_relationships + " relationships pending" }));
      });
      if (state.project && !list.some(function (p) { return p.project_id === state.project; })) {
        sel.appendChild(el("option", { value: state.project, text: state.project.slice(0, 10) }));
      }
      if (!state.project && list.length) { state.project = list[0].project_id; }
      sel.value = state.project;
    });
  }

  /* ---- side panel ---- */
  function showEmpty() { var p = $("panel"); clear(p); p.appendChild(el("p", { cls: "muted", text: "Click a record or a relationship." })); setPathButtons(null); }

  function setPathButtons(type) {
    $("path-why").disabled = type !== "Decision";
    $("path-history").disabled = type !== "Decision";
    $("path-affecting").disabled = type !== "Entity";
  }

  function pick(id) {
    cy.elements().unselect();
    var node = cy.getElementById(id);
    if (node.length) { node.select(); }
  }

  function selectRecord(id) {
    state.selected = id; state.kind = "record";
    return getJson("/api/record/" + encodeURIComponent(id), { project: state.project })
      .then(function (r) { pick(id); renderRecord(r); }).catch(fail);
  }

  function selectEdge(id) {
    state.selected = id; state.kind = "edge";
    return getJson("/api/edge/" + encodeURIComponent(id), { project: state.project })
      .then(function (e) { pick(id); renderEdge(e); }).catch(fail);
  }

  function reselect() {
    if (!state.selected) { showEmpty(); return Promise.resolve(); }
    return state.kind === "edge" ? selectEdge(state.selected) : selectRecord(state.selected);
  }

  function showMessage(res) {
    var p = $("panel");
    p.insertBefore(el("div", { cls: "message" + (res.ok ? "" : " error"), text: res.message }), p.firstChild);
  }

  function act(path, extra) {
    return postJson(path, extra).then(function (res) {
      return loadGraph().then(reselect).then(function () { showMessage(res); loadProjects(); });
    }).catch(fail);
  }

  function quotes(list) {
    return list.map(function (q) {
      return el("div", {}, [el("blockquote", { text: q.quote }), el("div", { cls: "meta", text: (q.said_at ? q.said_at.slice(0, 10) : "date unknown") + ", session " + q.session_id + ", turn " + q.turn_uuid })]);
    });
  }

  function historyList(list) {
    return el("ul", {}, list.map(function (h) {
      return el("li", { cls: "meta", text: h.at.slice(0, 19) + " " + h.actor + ": " + (h.from_status || "-") + " → " + h.to_status + " (" + h.reason + ")" });
    }));
  }

  function renderRecord(r) {
    var p = $("panel"); clear(p);
    setPathButtons(r.type);
    var tags = [badge(r.type), badge(r.status)];
    r.labels.forEach(function (l) { tags.push(badge(l, l === "needs_review" ? "flag" : "")); });
    if (r.pending) { tags.push(badge("pending", "pending")); }
    p.appendChild(el("div", {}, tags));
    p.appendChild(el("h2", { text: r.title }));
    if (r.flag_note) { p.appendChild(el("div", { cls: "warn", text: r.flag_note })); }
    p.appendChild(el("div", { cls: "meta", text: confidenceText(r.confidence) }));
    p.appendChild(el("div", { cls: "body", text: r.body }));
    if (r.aliases.length) { p.appendChild(el("div", { cls: "meta", text: "Also known as: " + r.aliases.join(", ") })); }
    r.matches.forEach(function (m) {
      var url = "/api/match/" + encodeURIComponent(m.match_id);
      p.appendChild(el("div", { cls: "warn", text: "Possibly the same as " + m.other_title }));
      p.appendChild(el("blockquote", { text: m.quote }));
      p.appendChild(el("div", { cls: "actions" }, [
        el("button", { type: "button", cls: "primary", text: "Same thing", onclick: function () { act(url + "/confirm"); } }),
        el("button", { type: "button", text: "Keep separate", onclick: function () { act(url + "/reject"); } }),
        el("button", { type: "button", cls: "link", text: "show it", onclick: function () { selectRecord(m.other_id); } }),
      ]));
    });
    r.merged.forEach(function (m) {
      p.appendChild(el("div", { cls: "actions" }, [
        el("button", { type: "button", text: "Unmerge " + m.title, onclick: function () { act("/api/record/" + encodeURIComponent(m.id) + "/unmerge"); } }),
      ]));
    });
    p.appendChild(el("h3", { text: "Source quotes (masked)" }));
    quotes(r.provenance).forEach(function (q) { p.appendChild(q); });
    var off = INACTIVE.indexOf(r.status) >= 0;
    var base = "/api/record/" + encodeURIComponent(r.id);
    p.appendChild(el("div", { cls: "actions" }, [
      el("button", { type: "button", cls: "primary", text: "Approve", disabled: off || r.status === "validated", onclick: function () { act(base + "/approve"); } }),
      el("button", { type: "button", cls: "danger", text: "Reject", disabled: off, onclick: function () { act(base + "/reject"); } }),
      el("button", { type: "button", text: "Edit", disabled: off, onclick: function () { renderEdit(r); } }),
      el("button", { type: "button", text: "Validate", disabled: off || r.status === "validated", onclick: function () { act(base + "/validate"); } }),
    ]));
    p.appendChild(el("h3", { text: "Connections" }));
    if (!r.connections.length) { p.appendChild(el("p", { cls: "muted", text: "none" })); }
    p.appendChild(el("ul", {}, r.connections.map(function (c) {
      return el("li", {}, [
        el("button", { type: "button", cls: "link", text: (c.direction === "out" ? "→ " : "← ") + c.type + ": " + c.other_title + " (" + c.status + ")",
          onclick: function () { selectRecord(c.other_id); } }),
        document.createTextNode(" "),
        el("button", { type: "button", cls: "link", text: "[relationship]", onclick: function () { selectEdge(c.edge_id); } }),
      ]);
    })));
    p.appendChild(el("h3", { text: "History" }));
    p.appendChild(historyList(r.history));
  }

  function renderEdit(r) {
    var p = $("panel"); clear(p);
    var title = el("input", { type: "text", value: r.title });
    var body = el("textarea", { value: r.body });
    p.appendChild(el("h2", { text: "Edit text" }));
    p.appendChild(el("p", { cls: "muted", text: "Text that still contains a secret or personal data is refused. Editing does not approve the record." }));
    p.appendChild(title); p.appendChild(body);
    p.appendChild(el("div", { cls: "actions" }, [
      el("button", { type: "button", cls: "primary", text: "Save", onclick: function () { act("/api/record/" + encodeURIComponent(r.id) + "/edit", { title: title.value, body: body.value }); } }),
      el("button", { type: "button", text: "Cancel", onclick: function () { reselect(); } }),
    ]));
  }

  function endButton(end) {
    return el("button", { type: "button", cls: "link", text: "[" + end.type + "] " + end.title + " (" + end.status + ")", onclick: function () { selectRecord(end.id); } });
  }

  function renderEdge(e) {
    var p = $("panel"); clear(p);
    setPathButtons(null);
    var tags = [badge("relationship"), badge(e.type), badge(e.status)];
    if (e.pending) { tags.push(badge("pending", "pending")); }
    p.appendChild(el("div", {}, tags));
    p.appendChild(el("h2", { text: e.type }));
    p.appendChild(el("div", {}, [el("span", { cls: "meta", text: "from " }), endButton(e.src)]));
    p.appendChild(el("div", {}, [el("span", { cls: "meta", text: "to " }), endButton(e.dst)]));
    p.appendChild(el("h3", { text: "Source quotes (masked)" }));
    quotes(e.provenance).forEach(function (q) { p.appendChild(q); });
    var base = "/api/edge/" + encodeURIComponent(e.id);
    var buttons = [];
    if (e.type === "SUPERSEDES") {
      if (e.would_do) { p.appendChild(el("div", { cls: "warn", text: "Confirming " + e.would_do + "." })); }
      buttons.push(el("button", { type: "button", cls: "primary", text: "Confirm supersession", disabled: !e.pending, onclick: function () { act(base + "/confirm-supersession"); } }));
    } else {
      buttons.push(el("button", { type: "button", cls: "primary", text: "Approve", disabled: !e.pending, onclick: function () { act(base + "/approve"); } }));
    }
    buttons.push(el("button", { type: "button", cls: "danger", text: "Reject", disabled: !e.pending, onclick: function () { act(base + "/reject"); } }));
    p.appendChild(el("div", { cls: "actions" }, buttons));
    p.appendChild(el("h3", { text: "History" }));
    p.appendChild(historyList(e.history));
  }

  /* ---- highlights and search ---- */
  function clearHighlight() { if (cy) { cy.elements().removeClass("faded hl match"); } }

  function highlight(kind) {
    if (!state.selected || state.kind !== "record") { return Promise.resolve(); }
    return getJson("/api/path", { project: state.project, record: state.selected, kind: kind }).then(function (res) {
      clearHighlight();
      var ids = res.node_ids.concat(res.edge_ids);
      var inGraph = ids.filter(function (id) { return cy.getElementById(id).length > 0; });
      cy.elements().addClass("faded");
      inGraph.forEach(function (id) { cy.getElementById(id).removeClass("faded").addClass("hl"); });
      var hidden = ids.length - inGraph.length;
      notice([res.note, hidden > 0 ? hidden + " item(s) not shown with the current filters" : ""].filter(Boolean).join(" — "));
    }).catch(fail);
  }

  function search() {
    var q = $("search").value.trim();
    clearHighlight();
    if (!q) { notice(""); return Promise.resolve(); }
    return getJson("/api/search", { project: state.project, q: q }).then(function (res) {
      var found = res.ids.filter(function (id) { return cy.getElementById(id).length > 0; });
      found.forEach(function (id) { cy.getElementById(id).addClass("match"); });
      if (found.length) { cy.fit(cy.nodes(".match"), 60); }
      notice(res.ids.length + " match(es), " + found.length + " shown");
    }).catch(fail);
  }

  /* ---- setup ---- */
  function legend() {
    var lg = $("legend");
    [["swatch dashed", "pending (dashed)"], ["swatch", "unverified"], ["swatch supported", "supported"],
      ["swatch validated", "validated (thick, ✓)"], ["swatch inactive", "rejected / superseded"],
      ["swatch flagged", "⚑ flagged: sensitive content was masked"]].forEach(function (x) {
      lg.appendChild(el("span", {}, [el("span", { cls: x[0] }), document.createTextNode(x[1])]));
    });
    lg.appendChild(el("span", { cls: "muted", text: "shapes: Decision rounded box, Evidence diamond, Alternative hexagon, Entity circle, Observation box, Artifact tag, Session barrel" }));
  }

  function wire() {
    $("project").addEventListener("change", function (ev) {
      state.project = ev.target.value; state.selected = null; state.kind = null; showEmpty(); loadGraph().catch(fail);
    });
    $("filter").addEventListener("change", function (ev) { state.filter = ev.target.value; loadGraph().catch(fail); });
    $("type").addEventListener("change", function (ev) { state.type = ev.target.value; loadGraph().catch(fail); });
    $("history").addEventListener("change", function (ev) { state.history = ev.target.checked; loadGraph().catch(fail); });
    $("refresh").addEventListener("click", function () { loadProjects().then(loadGraph).then(reselect).catch(fail); });
    $("relayout").addEventListener("click", function () { layout(false); });
    $("path-why").addEventListener("click", function () { highlight("why"); });
    $("path-history").addEventListener("click", function () { highlight("history"); });
    $("path-affecting").addEventListener("click", function () { highlight("affecting"); });
    $("path-clear").addEventListener("click", function () { clearHighlight(); notice(""); });
    $("search").addEventListener("keydown", function (ev) { if (ev.key === "Enter") { search(); } });
  }

  document.addEventListener("DOMContentLoaded", function () {
    initCy(); legend(); wire(); showEmpty();
    loadProjects().then(loadGraph).catch(fail);
  });
})();
