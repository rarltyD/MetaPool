"""The comparative Krona and the comparison report as self-contained HTML pages.

MetaPool's own sunburst in Krona's style; KronaTools cannot lay several samples over one
another. The rings are the joined taxon tree of the compared samples (compare_tree.py). A
taxon's angle is its mean share: each sample weighs the same whatever its number of reads,
and with controls the samples and the controls weigh half each, in every view (so the angle
does not change with the view). «By sample» cuts every taxon into one piece
per sample (or per group when the replicates are combined); «Fold difference» colours the
taxon by the ratio of the mean shares of the two groups. A click zooms in, the centre goes
one level up; the tooltip gives every sample's reads and shares. The report adds the table
of the chosen rank (filter, search, sort; a click on a row shows the taxon in the chart).

The data, the script and the style are inside the one file, so it opens without the
internet; the texts come translated from the window. The page is light only: the colours of
the chart are for a light ground, as in Krona. Its look is that of every page (look.py).
"""

from __future__ import annotations

import html
import json

from metapool.results import look

STYLE = look.ALWAYS_LIGHT + look.BASE + """main{max-width:1180px}
.mp-whole{padding:14px 16px 24px}
.mp-hint,.mp-note{color:var(--ink2);font-size:13px}
.mp-scroll{overflow-x:auto}
.mp-scroll table{width:100%}
td.num,th.num{text-align:right;white-space:nowrap}
.mp-sw{display:inline-block;width:12px;height:12px;vertical-align:-1px;margin-right:6px;flex:none}
.mp-wide{width:20px;margin-right:4px}
.mp-bar{display:flex;flex-wrap:wrap;gap:8px 18px;align-items:center;margin:4px 0 8px}
.mp-seg{display:inline-flex;margin-left:1px}
.mp-seg button{border:1px solid var(--axis);margin-left:-1px;background:var(--surface);padding:4px 14px;font:inherit;
color:var(--ink);cursor:pointer}
.mp-seg button:hover{background:var(--hover)}
.mp-seg button[aria-pressed="true"]{position:relative;background:var(--chosen);color:var(--accent);border-color:var(--accent)}
.mp-bar label{display:inline-flex;gap:6px;align-items:center;color:var(--ink2)}
input[type=search],select{font:inherit;padding:4px 8px;border:1px solid var(--axis);border-radius:3px;
background:var(--surface);color:var(--ink)}
input[type=search]{min-width:200px}
.mp-legend{display:flex;flex-wrap:wrap;gap:6px 16px;align-items:center;color:var(--ink2);font-size:13px;
margin:0 0 6px}
.mp-item{display:inline-flex;align-items:center;cursor:default}
.mp-crumbs{font-size:13px;color:var(--ink2);margin:0 0 4px;min-height:20px}
.mp-crumbs button{border:0;background:none;color:var(--accent);padding:0;font:inherit;cursor:pointer;
text-decoration:underline}
.mp-wrap{position:relative}
.mp-wrap svg{display:block;margin:0 auto;max-width:100%;height:auto}
.mp-tip{position:absolute;pointer-events:none;display:none;background:var(--surface);border:1px solid var(--axis);
padding:7px 10px;font-size:13px;box-shadow:0 1px 4px rgba(0,0,0,.2);max-width:380px;z-index:2}
.mp-tip table{width:auto}
.mp-tip td{border:0;padding:1px 8px 1px 0}
.mp-tip .mp-name{font-weight:600}
.mp-tip .mp-meta{color:var(--ink2);font-size:12px;margin-bottom:4px}
.mp-tip .mp-ratio{margin-top:4px;color:var(--ink2)}
.mp-label{font-size:12px;fill:#111;stroke:#fff;stroke-width:3px;paint-order:stroke;stroke-linejoin:round;
pointer-events:none}
.mp-hit{fill:transparent;stroke:#fff;stroke-width:1.5px;cursor:pointer}
.mp-piece{stroke:#fff;stroke-width:.6px}
.mp-thin{stroke:none}
.mp-more{fill:#b9b7b0;pointer-events:none}
.mp-over{fill:none;stroke:#111;stroke-width:2.5px;pointer-events:none}
.mp-mark{fill:none;stroke:#111;stroke-width:3px;pointer-events:none}
.mp-found{fill:none;stroke:#111;stroke-width:1.6px;stroke-dasharray:4 3;pointer-events:none}
.mp-center{fill:#fff;stroke:var(--axis);cursor:pointer}
.mp-ctext{font-size:13px;font-weight:600;fill:#111;text-anchor:middle;pointer-events:none}
.mp-csub{font-size:13px;fill:var(--ink2);text-anchor:middle;pointer-events:none}
.mp-chip{display:inline-block;border-radius:2px;padding:1px 7px;font-size:12.5px;white-space:nowrap}
.mp-c-only_sample,.mp-c-enriched{background:#fbe3d3;color:#6b2d00}
.mp-c-depleted,.mp-c-only_control{background:#d9e9f5;color:#00385a}
.mp-c-enriched_ns{background:#fdf3ec;color:#6b2d00;outline:1px dashed #e2a77f;outline-offset:-1px}
.mp-c-depleted_ns{background:#eef5fa;color:#00385a;outline:1px dashed #86b3d3;outline-offset:-1px}
.mp-c-similar{background:var(--head);color:var(--ink)}
.mp-c-few_reads{background:var(--stripe);color:var(--ink2)}
.mp-tools{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;margin:8px 0}
.mp-pager{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:10px 0 0;color:var(--ink2)}
.mp-pager button,.mp-th{font:inherit;cursor:pointer}
.mp-pager button{padding:4px 14px;border:1px solid var(--axis);background:var(--surface);color:var(--ink)}
.mp-pager button:disabled{color:var(--axis);cursor:default}
.mp-th{border:0;background:none;padding:0;color:inherit;text-align:inherit}
.mp-rows tbody tr{cursor:pointer}
.mp-rows tbody tr:hover{background:var(--hover)}
.mp-path{color:var(--ink2);font-size:12px}
.mp-samples td:first-child{width:28px}
ul{margin:0;padding-left:20px}
@media print{input,select,.mp-pager button,.mp-hint{display:none}}
"""

CHART_JS = r"""
(function () {
  "use strict";
  var TAU = 2 * Math.PI;

  // The steps of the fold view; compare_tree.fold_bin is the same rule.
  function foldBin(r) {
    return r <= -3 ? 0 : r <= -2 ? 1 : r <= -1 ? 2 : r < 1 ? 3 : r < 2 ? 4 : r < 3 ? 5 : 6;
  }

  // What the fold view colours: the ratio of the two mean shares with half a read added to every
  // count. A taxon found in one group only is never coloured towards the other one: where that one
  // has far fewer reads, its half read would outweigh all that was found.
  function foldRatio(a, b, smoothA, smoothB) {
    var ratio = smoothA / smoothB;
    if (a > 0 && !(b > 0)) return Math.max(ratio, 1);
    if (b > 0 && !(a > 0)) return Math.min(ratio, 1);
    return ratio;
  }

  // Arcs of the subtree of `focus`: the focus is the whole circle (rel 0), its descendants the
  // rings 1..maxRings; an arc too thin to see is not drawn, nor anything under it.
  function layoutArcs(kids, weight, focus, maxRings, minArc) {
    var total = weight[focus], arcs = [], deepest = 0;
    if (!(total > 0)) return {arcs: [{i: focus, a0: 0, a1: TAU, rel: 0}], rings: 3};
    function visit(i, a0, rel) {
      arcs.push({i: i, a0: a0, a1: a0 + weight[i] / total * TAU, rel: rel});
      if (rel > deepest) deepest = rel;
      if (rel >= maxRings) return;
      var order = kids[i].slice().sort(function (x, y) { return weight[y] - weight[x] || x - y; });
      var a = a0;
      for (var c = 0; c < order.length; c++) {
        var width = weight[order[c]] / total * TAU;
        if (width < minArc) break;
        visit(order[c], a, rel + 1);
        a += width;
      }
    }
    visit(focus, 0, 0);
    return {arcs: arcs, rings: Math.max(deepest, 3)};
  }

  // A group's mean share of one node (`row`: its count in each sample), times the group's scale.
  // In «By sample» a sample of a group of n has the scale 1/n, so with controls the samples and the
  // controls weigh half each in every view, and a taxon keeps its angle when the view changes.
  function meanShare(row, objects, group) {
    var sum = 0;
    for (var m = 0; m < group.members.length; m++) sum += row[group.members[m]] / objects[group.members[m]];
    return sum / group.members.length * (group.scale || 1);
  }
  function weightsOf(counts, objects, list) {
    var w = new Float64Array(counts.length);
    for (var i = 0; i < counts.length; i++) {
      var sum = 0;
      for (var g = 0; g < list.length; g++) sum += meanShare(counts[i], objects, list[g]);
      w[i] = sum;
    }
    return w;
  }
  function perSample(series, groups) {
    var size = {};
    (groups || []).forEach(function (group) {
      group.members.forEach(function (k) { size[k] = group.members.length; });
    });
    return series.map(function (s, k) {
      return {label: s.label + (s.role_label ? " (" + s.role_label + ")" : ""), color: s.color, members: [k],
              scale: size[k] ? 1 / size[k] : 1};
    });
  }

  // The longest straight label along the tangent at the middle of the ring r0..r1 in a sector of
  // `span` radians: it must stay inside the outer circle and inside the sector's chord.
  function straightRoom(r0, r1, span) {
    var rm = (r0 + r1) / 2, inside = 2 * Math.sqrt(Math.max(0, (r1 - 2) * (r1 - 2) - rm * rm));
    return span >= Math.PI ? inside : Math.min(inside, 2 * rm * Math.sin(span / 2));
  }

  if (typeof document === "undefined") {  // unit tests run the pure parts under node
    globalThis.MetaPoolComparisonTest = {foldBin: foldBin, foldRatio: foldRatio, layoutArcs: layoutArcs, weightsOf: weightsOf,
                                         perSample: perSample, straightRoom: straightRoom};
    return;
  }

  var DATA = JSON.parse(document.getElementById("mp-data").textContent);
  var TX = DATA.texts || {};
  var LANG = document.documentElement.lang || "en";
  var SERIES = DATA.series || [];
  var PERCENT = DATA.percent || "%";  // with a space before it where the language wants one
  var has = Object.prototype.hasOwnProperty;

  function tr(key, values) {
    var text = has.call(TX, key) ? TX[key] : key;
    return values ? text.replace(/\{(\w+)\}/g, function (all, name) {
      return has.call(values, name) ? String(values[name]) : all;
    }) : text;
  }
  var formats = {};
  function number(value, digits) {
    if (!formats[digits]) {
      formats[digits] = new Intl.NumberFormat(LANG, {minimumFractionDigits: digits, maximumFractionDigits: digits});
    }
    return formats[digits].format(value);
  }
  function percent(value) {  // value in percent
    if (value === 0) return "0" + PERCENT;
    if (value < 0.001) return "<" + number(0.001, 3) + PERCENT;
    return number(value, value >= 10 ? 1 : value >= 1 ? 2 : 3) + PERCENT;
  }
  function times(ratio) { return number(ratio, ratio >= 100 ? 0 : ratio >= 10 ? 1 : 2); }
  function esc(text) {
    return String(text).replace(/[&<>"']/g, function (c) {
      return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c];
    });
  }
  function el(tag, attrs, text) {
    var node = document.createElement(tag);
    for (var key in attrs || {}) if (has.call(attrs, key)) node.setAttribute(key, attrs[key]);
    if (text !== undefined && text !== null) node.textContent = text;
    return node;
  }
  function swatch(colour, wide) {
    var node = el("span", {"class": wide ? "mp-sw mp-wide" : "mp-sw"});
    node.style.background = colour;
    return node;
  }

  function makeChart(host) {
    var T = DATA.tree, n = T.parent.length, K = SERIES.length;
    var kids = [], index = {}, i;
    for (i = 0; i < n; i++) kids.push([]);
    for (i = 1; i < n; i++) kids[T.parent[i]].push(i);
    for (i = 0; i < n; i++) if (T.taxid[i]) index[T.taxid[i]] = i;
    var OBJECTS = SERIES.map(function (s) { return s.objects; });
    function share(i, k) { return T.counts[i][k] / SERIES[k].objects; }
    function mean(i, group) { return meanShare(T.counts[i], OBJECTS, group); }
    function smooth(i, group) {  // half a read added to every count, as in the table's test
      var sum = 0;
      for (var m = 0; m < group.members.length; m++) {
        var k = group.members[m];
        sum += (T.counts[i][k] + 0.5) / SERIES[k].objects;
      }
      return sum / group.members.length;
    }
    var EACH = perSample(SERIES, DATA.groups);
    var FOLD = DATA.fold ? [DATA.fold.first, DATA.fold.second] : null;
    var state = {mode: "split", combine: !DATA.each, focus: 0, mark: -1, query: "", hits: [], next: 0};
    var MAX_RINGS = 7, MIN_ARC = 0.004;

    function groups() {
      if (state.mode === "fold") return FOLD;
      return state.combine ? DATA.groups : EACH;
    }
    var cache = {};
    function weights() {
      var key = state.mode === "fold" ? "fold" : state.combine ? "groups" : "each";
      if (!cache[key]) {
        cache[key] = weightsOf(T.counts, OBJECTS, groups());
      }
      return cache[key];
    }

    host.innerHTML = "";
    var bar = el("div", {"class": "mp-bar"});
    var seg = el("div", {"class": "mp-seg", role: "group"});
    var bySample = el("button", {type: "button"}, tr("By sample"));
    var byFold = el("button", {type: "button"}, tr("Fold difference"));
    seg.appendChild(bySample);
    if (FOLD) seg.appendChild(byFold);
    bar.appendChild(seg);
    var combineLabel = null, combineBox = null, combineNote = null;
    var canCombine = DATA.groups && DATA.each && DATA.groups.some(function (g) { return g.members.length > 1; });
    if (canCombine) {
      combineLabel = el("label");
      combineBox = el("input", {type: "checkbox"});
      combineLabel.appendChild(combineBox);
      combineLabel.appendChild(document.createTextNode(tr("Combine replicates (samples against controls)")));
      bar.appendChild(combineLabel);
    } else if (DATA.groups && !DATA.each) {
      combineNote = el("span", {"class": "mp-note"}, tr("More than three samples or controls: the replicates are combined."));
      bar.appendChild(combineNote);
    }
    var findLabel = el("label");
    var find = el("input", {type: "search", placeholder: tr("Find a taxon"), "aria-label": tr("Find a taxon")});
    var found = el("span", {"class": "mp-note"});
    findLabel.appendChild(find);
    findLabel.appendChild(found);
    bar.appendChild(findLabel);
    host.appendChild(bar);
    var legend = el("div", {"class": "mp-legend"});
    var crumbs = el("div", {"class": "mp-crumbs"});
    var wrap = el("div", {"class": "mp-wrap"});
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", tr("Comparative Krona"));
    var tip = el("div", {"class": "mp-tip"});
    wrap.appendChild(svg);
    wrap.appendChild(tip);
    host.appendChild(legend);
    host.appendChild(crumbs);
    host.appendChild(wrap);
    host.appendChild(el("p", {"class": "mp-hint"}, tr("Click a sector to zoom in; click the centre to go one level up.")));

    var measure = document.createElement("canvas").getContext("2d");
    measure.font = "12px " + window.getComputedStyle(document.body).fontFamily;
    function width(text) { return measure.measureText(text).width; }
    function fit(text, room) {
      if (width(text) <= room) return text;
      var cut = text;
      while (cut.length > 1 && width(cut + "\u2026") > room) cut = cut.slice(0, -1);
      return cut + "\u2026";
    }
    function f2(x) { return x.toFixed(2); }
    function point(c, r, a) { return [c + r * Math.sin(a), c - r * Math.cos(a)]; }
    function arcPath(c, r0, r1, a0, a1) {
      if (a1 - a0 >= TAU - 1e-9) {
        return "M" + f2(c) + " " + f2(c - r1) + "A" + f2(r1) + " " + f2(r1) + " 0 1 1 " + f2(c) + " " + f2(c + r1) +
          "A" + f2(r1) + " " + f2(r1) + " 0 1 1 " + f2(c) + " " + f2(c - r1) + "Z" +
          "M" + f2(c) + " " + f2(c - r0) + "A" + f2(r0) + " " + f2(r0) + " 0 1 0 " + f2(c) + " " + f2(c + r0) +
          "A" + f2(r0) + " " + f2(r0) + " 0 1 0 " + f2(c) + " " + f2(c - r0) + "Z";
      }
      var large = a1 - a0 > Math.PI ? 1 : 0;
      var p1 = point(c, r1, a0), p2 = point(c, r1, a1), p3 = point(c, r0, a1), p4 = point(c, r0, a0);
      return "M" + f2(p1[0]) + " " + f2(p1[1]) + "A" + f2(r1) + " " + f2(r1) + " 0 " + large + " 1 " + f2(p2[0]) +
        " " + f2(p2[1]) + "L" + f2(p3[0]) + " " + f2(p3[1]) + "A" + f2(r0) + " " + f2(r0) + " 0 " + large + " 0 " +
        f2(p4[0]) + " " + f2(p4[1]) + "Z";
    }
    function label(name, r0, r1, a0, a1, c) {
      var full = a1 - a0 >= TAU - 1e-9, rm = (r0 + r1) / 2, am = full ? 0 : (a0 + a1) / 2;
      var room = straightRoom(r0, r1, a1 - a0), ring = r1 - r0, deg = am * 180 / Math.PI, text = null, turn = 0;
      var along = deg > 90 && deg < 270 ? deg + 180 : deg, across = deg > 180 ? deg + 90 : deg - 90;
      if (ring >= 14 && width(name) + 10 <= room) { text = name; turn = along; }
      else if ((a1 - a0) * rm >= 14 && width(name) + 8 <= ring) { text = name; turn = across; }
      else if (ring >= 14 && room >= 48) {
        var cut = fit(name, room - 10);
        if (cut.length > 4) { text = cut; turn = along; }
      }
      if (text === null) return "";
      var p = point(c, rm, am);
      return '<text class="mp-label" x="' + f2(p[0]) + '" y="' + f2(p[1]) + '" transform="rotate(' + turn.toFixed(1) +
        " " + f2(p[0]) + " " + f2(p[1]) + ')" text-anchor="middle" dominant-baseline="central">' + esc(text) + "</text>";
    }

    var arcs = [], paths = [];
    function render() {
      var list = groups(), w = weights(), lay = layoutArcs(kids, w, state.focus, MAX_RINGS, MIN_ARC);
      var room = host.clientWidth || 640, limit = 820;
      if (host.getAttribute("data-fill") === "window") {
        limit = Math.max(320, window.innerHeight - wrap.getBoundingClientRect().top - 40);
      }
      var size = Math.floor(Math.max(300, Math.min(room, limit)));
      var c = size / 2, outer = c - 8, inner = Math.max(34, size * 0.11), ring = (outer - inner) / lay.rings;
      var total = w[state.focus], parts = [], hits = [], labels = [], fold = state.mode === "fold";
      arcs = lay.arcs;
      paths = [];
      for (var j = 1; j < arcs.length; j++) {
        var arc = arcs[j], i = arc.i, r0 = inner + (arc.rel - 1) * ring, r1 = r0 + ring;
        var d = arcPath(c, r0, r1, arc.a0, arc.a1);
        paths[j] = d;
        if (fold) {
          var colour = DATA.fold.colors[foldBin(Math.log2(foldRatio(mean(i, FOLD[0]), mean(i, FOLD[1]),
                                                                    smooth(i, FOLD[0]), smooth(i, FOLD[1]))))];
          parts.push('<path d="' + d + '" fill="' + colour + '"/>');
        } else {
          var a = arc.a0;
          for (var g = 0; g < list.length; g++) {
            var piece = mean(i, list[g]) / total * TAU;
            if (piece > 1e-4) {  // a piece narrower than 3 px keeps its colour: no white edge on it
              parts.push('<path class="mp-piece' + (piece * r1 < 3 ? " mp-thin" : "") + '" data-g="' + g + '" d="' +
                arcPath(c, r0, r1, a, a + piece) + '" fill="' + list[g].color + '"/>');
            }
            a += piece;
          }
        }
        hits.push('<path class="mp-hit' + ((arc.a1 - arc.a0) * r1 < 3 ? " mp-thin" : "") + '" data-j="' + j +
          '" d="' + d + '"/>');
        if (arc.rel === MAX_RINGS && kids[i].length) {
          hits.push('<path class="mp-more" d="' + arcPath(c, r1 + 2, r1 + 5, arc.a0, arc.a1) + '"/>');
        }
        labels.push(label(T.name[i], r0, r1, arc.a0, arc.a1, c));
      }
      var middle = '<circle class="mp-center" data-j="0" cx="' + f2(c) + '" cy="' + f2(c) + '" r="' + f2(inner) + '"/>' +
        '<text class="mp-ctext" x="' + f2(c) + '" y="' + f2(state.focus ? c - 7 : c) + '" dominant-baseline="central">' +
        esc(fit(T.name[state.focus], 2 * inner - 14)) + "</text>" +
        (state.focus ? '<text class="mp-csub" x="' + f2(c) + '" y="' + f2(c + 12) + '" dominant-baseline="central">\u2191</text>' : "");
      svg.setAttribute("viewBox", "0 0 " + size + " " + size);
      svg.setAttribute("width", size);
      svg.setAttribute("height", size);
      svg.innerHTML = "<g>" + parts.join("") + "</g><g>" + hits.join("") + "</g><g>" + labels.join("") + "</g>" + middle +
        '<g class="mp-marks"></g><path class="mp-over" d=""/>';
      marks();
      drawLegend(list);
      drawCrumbs();
      bySample.setAttribute("aria-pressed", String(state.mode === "split"));
      byFold.setAttribute("aria-pressed", String(state.mode === "fold"));
      if (combineLabel) combineLabel.style.display = fold ? "none" : "";
      if (combineNote) combineNote.style.display = fold ? "none" : "";
    }
    function matches(i) {
      return T.name[i].toLowerCase().indexOf(state.query) >= 0 || T.taxid[i] === state.query;
    }
    function marks() {
      var group = svg.querySelector(".mp-marks"), out = "";
      for (var j = 1; j < arcs.length; j++) {
        var i = arcs[j].i;
        if (i === state.mark) out += '<path class="mp-mark" d="' + paths[j] + '"/>';
        else if (state.query && matches(i)) out += '<path class="mp-found" d="' + paths[j] + '"/>';
      }
      group.innerHTML = out;
    }
    function drawLegend(list) {
      legend.innerHTML = "";
      if (state.mode === "fold") {
        legend.appendChild(el("span", null, DATA.fold.second.more));
        var names = ["\u22658\u00d7", "4\u00d7", "2\u00d7", tr("about equal"), "2\u00d7", "4\u00d7", "\u22658\u00d7"];
        for (var b = 0; b < 7; b++) {
          var step = el("span", {"class": "mp-item"});
          step.appendChild(swatch(DATA.fold.colors[b], true));
          step.appendChild(document.createTextNode(names[b]));
          legend.appendChild(step);
        }
        legend.appendChild(el("span", null, DATA.fold.first.more));
        return;
      }
      list.forEach(function (group, g) {
        var item = el("span", {"class": "mp-item"});
        item.appendChild(swatch(group.color));
        item.appendChild(document.createTextNode(group.label +
          (group.members.length > 1 ? " \u2014 " + tr("mean of {count}", {count: group.members.length}) : "")));
        item.addEventListener("mouseenter", function () { dim(g); });
        item.addEventListener("mouseleave", function () { dim(-1); });
        legend.appendChild(item);
      });
    }
    function dim(g) {
      var pieces = svg.querySelectorAll(".mp-piece");
      for (var p = 0; p < pieces.length; p++) {
        pieces[p].style.opacity = g < 0 || +pieces[p].getAttribute("data-g") === g ? "" : "0.18";
      }
    }
    function drawCrumbs() {
      crumbs.innerHTML = "";
      var chain = [];
      for (var i = state.focus; i >= 0; i = T.parent[i]) chain.unshift(i);
      chain.forEach(function (node, position) {
        if (position) crumbs.appendChild(document.createTextNode(" \u203a "));
        if (node === state.focus) {
          crumbs.appendChild(el("span", null, T.name[node]));
        } else {
          var link = el("button", {type: "button"}, T.name[node]);
          link.addEventListener("click", function () { state.focus = node; state.mark = -1; render(); });
          crumbs.appendChild(link);
        }
      });
    }
    function tipHtml(i) {
      var f = state.focus, inside = f > 0 && i !== f, meta = [];
      var out = '<div class="mp-name">' + esc(T.name[i]) + "</div>";
      if (T.rank[i] && T.rank[i] !== "no rank") meta.push(esc(T.rank[i]));
      if (T.taxid[i]) meta.push("taxid " + esc(T.taxid[i]));
      if (meta.length) out += '<div class="mp-meta">' + meta.join(", ") + "</div>";
      out += "<table><tr><td></td><td></td><td class='num'>" + esc(DATA.unit) + "</td><td class='num'>" +
        esc(tr("of all")) + "</td>" + (inside ? "<td class='num'>" + esc(tr("of {name}", {name: T.name[f]})) + "</td>" : "") +
        "</tr>";
      for (var k = 0; k < K; k++) {
        var count = T.counts[i][k], base = T.counts[f][k];
        out += "<tr><td><span class='mp-sw' style='background:" + SERIES[k].color + "'></span></td><td>" +
          esc(SERIES[k].label) + "</td><td class='num'>" + number(count, 0) + "</td><td class='num'>" +
          percent(100 * share(i, k)) + "</td>" +
          (inside ? "<td class='num'>" + (base ? percent(100 * count / base) : "\u2013") + "</td>" : "") + "</tr>";
      }
      out += "</table>";
      if (FOLD) {
        var a = mean(i, FOLD[0]), b = mean(i, FOLD[1]), line = "";
        if (a > 0 && b > 0) line = FOLD[0].label + " / " + FOLD[1].label + ": " + times(a / b) + "\u00d7";
        else if (a > 0) line = FOLD[0].only;
        else if (b > 0) line = FOLD[1].only;
        if (line) out += '<div class="mp-ratio">' + esc(line) + "</div>";
      }
      return out;
    }
    function target(event) {
      return event.target && event.target.closest ? event.target.closest("[data-j]") : null;
    }
    svg.addEventListener("mousemove", function (event) {
      var hit = target(event), over = svg.querySelector(".mp-over");
      if (!hit) { tip.style.display = "none"; over.setAttribute("d", ""); return; }
      var j = +hit.getAttribute("data-j");
      over.setAttribute("d", j ? paths[j] : "");
      tip.innerHTML = tipHtml(arcs[j].i);
      tip.style.display = "block";
      var box = wrap.getBoundingClientRect(), x = event.clientX - box.left + 16, y = event.clientY - box.top + 16;
      if (x + tip.offsetWidth > box.width) x = Math.max(0, event.clientX - box.left - tip.offsetWidth - 16);
      if (y + tip.offsetHeight > box.height) y = Math.max(0, event.clientY - box.top - tip.offsetHeight - 16);
      tip.style.left = x + "px";
      tip.style.top = y + "px";
    });
    svg.addEventListener("mouseleave", function () {
      tip.style.display = "none";
      svg.querySelector(".mp-over").setAttribute("d", "");
    });
    svg.addEventListener("click", function (event) {
      var hit = target(event);
      if (!hit) return;
      var j = +hit.getAttribute("data-j");
      if (j === 0) {
        if (state.focus > 0) { state.focus = T.parent[state.focus]; render(); }
        return;
      }
      var i = arcs[j].i;
      if (kids[i].length) { state.focus = i; state.mark = -1; render(); }
      else { state.mark = i; marks(); }
    });
    bySample.addEventListener("click", function () { state.mode = "split"; render(); });
    byFold.addEventListener("click", function () { state.mode = "fold"; render(); });
    if (combineBox) combineBox.addEventListener("change", function () { state.combine = combineBox.checked; render(); });
    find.addEventListener("input", function () {
      state.query = find.value.trim().toLowerCase();
      state.hits = [];
      state.next = 0;
      if (state.query) for (var i = 1; i < n; i++) if (matches(i)) state.hits.push(i);
      found.textContent = state.query ? tr("{count} found", {count: state.hits.length}) : "";
      marks();
    });
    find.addEventListener("keydown", function (event) {
      if (event.key !== "Enter" || !state.hits.length) return;
      event.preventDefault();
      show(state.hits[state.next++ % state.hits.length]);
    });
    function show(i) {
      // The taxon in its context (its parent in the centre), or itself in the centre when it
      // would be too thin to see there.
      var w = weights(), parent = i > 0 ? T.parent[i] : 0;
      state.focus = i > 0 && w[parent] > 0 && w[i] / w[parent] * TAU >= 0.05 ? parent : i;
      state.mark = i;
      render();
    }
    function showTaxid(taxid) {
      var i = index[String(taxid)];
      if (i === undefined) return false;
      show(i);
      return true;
    }
    function fromHash() {
      var wanted = /taxid=([^&]+)/.exec(window.location.hash), taxid;
      if (!wanted) return;
      try {
        taxid = decodeURIComponent(wanted[1]);
      } catch (error) {
        return;  // a malformed address (e.g. «#taxid=%») is ignored; the chart and the table still work
      }
      showTaxid(taxid);
    }
    window.addEventListener("hashchange", fromHash);
    var pending = 0;
    window.addEventListener("resize", function () {
      window.cancelAnimationFrame(pending);
      pending = window.requestAnimationFrame(render);
    });
    render();
    fromHash();
    return {show: showTaxid};
  }

  function makeTable(host, chart) {
    var TB = DATA.table, rows = TB.rows, CAT = TB.categories;
    var ORDER = ["only_sample", "enriched", "enriched_ns", "similar", "depleted_ns", "depleted", "only_control",
                 "few_reads"];
    var DIFF = {only_sample: 1, enriched: 1, enriched_ns: 1, depleted_ns: 1, depleted: 1, only_control: 1};
    var state = {filter: "all", query: "", sort: null, desc: true, page: 0}, PAGE = 100;
    var cols = [];
    if (TB.controlled) {
      cols.push({key: "c", title: tr("Summary"), value: function (r) { return ORDER.indexOf(r.c); },
                 cell: function (r) { return "<span class='mp-chip mp-c-" + r.c + "'>" + esc(CAT[r.c]) + "</span>"; }});
    }
    cols.push({key: "n", title: tr("Taxon"), value: function (r) { return r.n.toLowerCase(); },
               cell: function (r) { return esc(r.n) + "<div class='mp-path'>taxid " + esc(r.t) + "</div>"; }});
    TB.labels.forEach(function (label, k) {
      cols.push({key: "s" + k, title: label, colour: SERIES[k] ? SERIES[k].color : null, num: true,
                 value: function (r) { return r.s[k]; },
                 cell: function (r) { return "<span title='" + esc(DATA.unit + ": " + number(r.r[k], 0)) + "'>" + percent(r.s[k]) + "</span>"; }});
    });
    if (TB.controlled) {
      cols.push({key: "ms", title: tr("Share in samples"), num: true, value: function (r) { return r.ms; },
                 cell: function (r) { return percent(r.ms); }});
      cols.push({key: "mc", title: tr("Share in control"), num: true, value: function (r) { return r.mc; },
                 cell: function (r) { return percent(r.mc); }});
      cols.push({key: "d", title: tr("Difference, pp"), num: true, value: function (r) { return r.d; },
                 cell: function (r) { return (r.d > 0 ? "+" : r.d < 0 ? "\u2212" : "") + number(Math.abs(r.d), 3); }});
      cols.push({key: "x", title: tr("Ratio"), num: true, value: function (r) { return r.x === null ? Infinity : r.x; },
                 cell: function (r) { return r.x === null ? "\u221e" : times(r.x); }});
      if (TB.tested) {
        cols.push({key: "q", title: "q", num: true, value: function (r) { return r.q === null ? 2 : r.q; },
                   cell: function (r) { return r.q === null ? "" : r.q.toPrecision(3).replace(".", number(0.1, 1).charAt(1)); }});
      }
    } else {
      cols.push({key: "sp", title: tr("Spread, pp"), num: true, value: function (r) { return r.sp; },
                 cell: function (r) { return number(r.sp, 3); }});
    }
    var tools = el("div", {"class": "mp-tools"});
    if (TB.controlled) {
      var pick = el("select", {"aria-label": tr("Show")});
      [["all", tr("All taxa")], ["diff", tr("Differences only")]].concat(ORDER.map(function (key) {
        return [key, CAT[key]];
      })).forEach(function (option) { pick.appendChild(el("option", {value: option[0]}, option[1])); });
      pick.addEventListener("change", function () { state.filter = pick.value; state.page = 0; draw(); });
      var shown = el("label", null, tr("Show") + " ");
      shown.appendChild(pick);
      tools.appendChild(shown);
    }
    var find = el("input", {type: "search", placeholder: tr("Find in the table"), "aria-label": tr("Find in the table")});
    find.addEventListener("input", function () { state.query = find.value.trim().toLowerCase(); state.page = 0; draw(); });
    tools.appendChild(find);
    if (chart) tools.appendChild(el("span", {"class": "mp-note"}, tr("Click a row to show the taxon in the chart.")));
    host.appendChild(tools);
    var scroll = el("div", {"class": "mp-scroll"}), table = el("table", {"class": "mp-rows"});
    scroll.appendChild(table);
    host.appendChild(scroll);
    var pager = el("div", {"class": "mp-pager"});
    host.appendChild(pager);
    function visible() {
      var list = rows.filter(function (r) {
        if (state.filter === "diff" && !DIFF[r.c]) return false;
        if (state.filter !== "all" && state.filter !== "diff" && r.c !== state.filter) return false;
        if (state.query && r.n.toLowerCase().indexOf(state.query) < 0 && String(r.t) !== state.query &&
            String(r.p || "").toLowerCase().indexOf(state.query) < 0) return false;
        return true;
      });
      if (state.sort !== null) {
        var col = cols.filter(function (c) { return c.key === state.sort; })[0], sign = state.desc ? -1 : 1;
        list = list.map(function (r, at) { return [r, at]; }).sort(function (x, y) {
          var a = col.value(x[0]), b = col.value(y[0]);
          return a < b ? -sign : a > b ? sign : x[1] - y[1];
        }).map(function (pair) { return pair[0]; });
      }
      return list;
    }
    function draw() {
      var list = visible(), total = list.length, pages = Math.max(1, Math.ceil(total / PAGE));
      if (state.page >= pages) state.page = pages - 1;
      var first = state.page * PAGE, part = list.slice(first, first + PAGE);
      var head = "<thead><tr>" + cols.map(function (c) {
        var arrow = state.sort === c.key ? (state.desc ? " \u25bc" : " \u25b2") : "";
        return "<th" + (c.num ? " class='num'" : "") + "><button type='button' class='mp-th' data-key='" + c.key + "'>" +
          (c.colour ? "<span class='mp-sw' style='background:" + c.colour + "'></span>" : "") + esc(c.title) + arrow +
          "</button></th>";
      }).join("") + "</tr></thead>";
      var body = "<tbody>" + part.map(function (r) {
        return "<tr data-taxid='" + esc(r.t) + "' title='" + esc(r.p || r.n) + "'>" + cols.map(function (c) {
          return "<td" + (c.num ? " class='num'" : "") + ">" + c.cell(r) + "</td>";
        }).join("") + "</tr>";
      }).join("") + "</tbody>";
      table.innerHTML = head + body;
      pager.innerHTML = "";
      pager.appendChild(el("span", null, tr("Rows {first}\u2013{last} of {total}",
        {first: total ? first + 1 : 0, last: first + part.length, total: total})));
      if (pages > 1) {
        var back = el("button", {type: "button"}, tr("Previous page")), ahead = el("button", {type: "button"}, tr("Next page"));
        back.disabled = state.page === 0;
        ahead.disabled = state.page >= pages - 1;
        back.addEventListener("click", function () { state.page -= 1; draw(); });
        ahead.addEventListener("click", function () { state.page += 1; draw(); });
        pager.appendChild(back);
        pager.appendChild(ahead);
      }
    }
    table.addEventListener("click", function (event) {
      var head = event.target.closest("button[data-key]");
      if (head) {
        var key = head.getAttribute("data-key");
        if (state.sort === key) state.desc = !state.desc;
        else { state.sort = key; state.desc = key !== "n"; }
        draw();
        return;
      }
      var row = event.target.closest("tr[data-taxid]");
      if (row && chart && chart.show(row.getAttribute("data-taxid"))) {
        document.getElementById("mp-chart").scrollIntoView({behavior: "smooth", block: "start"});
      }
    });
    draw();
  }

  var chart = null, chartHost = document.getElementById("mp-chart"), tableHost = document.getElementById("mp-table");
  if (chartHost && DATA.tree) chart = makeChart(chartHost);
  if (tableHost && DATA.table) makeTable(tableHost, chart);
})();
"""

# Keys of every tr("...") in CHART_JS: unit tests check that each one is in compare_report.TEXTS.
if "</script" in CHART_JS.lower() or "</style" in STYLE.lower():
    raise RuntimeError("The chart script or style would end its own HTML element")


def embed_json(value) -> str:
    """JSON for a <script type="application/json"> element: nothing in it can close the element."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (text.replace("&", "\\u0026").replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029"))


def page(*, language: str, title: str, body_class: str, content: str, data: dict) -> str:
    """A whole HTML page: the given content, then the data, the script and the style inline."""
    return ("<!doctype html>\n"
            f'<html lang="{html.escape(language, quote=True)}">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f"<title>{html.escape(title)}</title>\n<style>{STYLE}</style>\n</head>\n"
            f'<body class="{body_class}">\n{content}\n'
            f'<script type="application/json" id="mp-data">{embed_json(data)}</script>\n'
            f"<script>{CHART_JS}</script>\n</body>\n</html>\n")
