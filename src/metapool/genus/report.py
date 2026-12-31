"""report.html: one page with everything an analysis found, for a browser, without the internet.

Python writes the words and the plain tables, the script draws the charts from the numbers in the page. Colours, marks and
hover follow one rule everywhere: a colour is a taxon, a step or a group, eight at most and the rest grey; whatever a chart
shows is in a table beside it, and the full tables lie in the folder.
"""

from __future__ import annotations

from collections.abc import Callable
import html

from metapool.genus import NAME, tables
from metapool.genus.route import Settings
from metapool.genus.words import Text, number
from metapool.gui.i18n import DECIMAL_COMMA, percent, percent_sign
from metapool.results import look
from metapool.results.compare_chart import embed_json

RANK_TITLES = {"domain": "Domain", "supergroup": "Supergroup", "division": "Division", "subdivision": "Subdivision", "kingdom": "Kingdom",
               "phylum": "Phylum", "class": "Class", "order": "Order", "family": "Family", "genus": "Genus", "species": "Species"}
PART_TITLES = ("kept", "no primers", "not merged", "too many errors", "no ITS region", "chimeras", "near no ASV", "left out by the filters")
ONE_FILE = {"too many errors": "too many errors or another length"}  # of reads in one file, which are not merged: step 3 looks at the length too
METRICS = {"bray-curtis": "Bray–Curtis: by the numbers of reads", "jaccard": "Jaccard: by the ASVs alone"}
SCRIPT_TEXTS = ("the rest", "Reads", "ASVs", "Axis {number}: {share} of the differences", "compared at {count} reads",
                "Negative controls", "No group", *PART_TITLES, *ONE_FILE.values(), *RANK_TITLES.values(), *METRICS.values())
SHOWN_TAXA, SHOWN_ASVS, SHOWN_DISTANCES = 40, 300, 40
CITATIONS = {
    "cutadapt": "Martin M. (2011) EMBnet.journal 17:10–12. doi:10.14806/ej.17.1.200",
    "vsearch": "Rognes T. et al. (2016) PeerJ 4:e2584. doi:10.7717/peerj.2584",
    "unoise": "Edgar R. C. (2016) UNOISE2. bioRxiv 081257. doi:10.1101/081257",
    "uchime": "Edgar R. C. (2016) UCHIME2. bioRxiv 074252. doi:10.1101/074252",
    "sintax": "Edgar R. C. (2016) SINTAX. bioRxiv 074161. doi:10.1101/074161"}
CITED_FOR_THE_REGION = ("Bengtsson-Palme J. et al. (2013) ITSx. Methods Ecol. Evol. 4:914–919. doi:10.1111/2041-210X.12073",
                        "Eddy S. R. (2011) HMMER. PLoS Comput. Biol. 7:e1002195. doi:10.1371/journal.pcbi.1002195")


def parts(settings: Settings) -> list[tuple[tuple[str, ...], str]]:
    """The steps at which reads leave, as the chart shows them: (keys of Sample.counts, title)."""
    keys = (("kept",), ("no primers", "too short"), ("not merged",), ("poor",), ("no region",), ("chimeras",), ("near nothing",),
            tables.taken_out(settings))
    return [(which, title) for which, title in zip(keys, PART_TITLES) if which != ("no region",) or settings.region]


STYLE = look.AS_BROWSER + """:root{--heat:37,125,224;--rest:#b4b4b4;
--c1:#257de0;--c2:#f47230;--c3:#00b894;--c4:#f2a600;--c5:#ee7fac;--c6:#008a17;--c7:#6a4ce2;--c8:#ec4647}
@media (prefers-color-scheme:dark){:root{--heat:51,140,237;--rest:#6a6a6a;
--c1:#338ced;--c2:#e76624;--c3:#00a888;--c4:#d28e05;--c5:#e24d8b;--c6:#0aac23;--c7:#9887ef;--c8:#eb6263}}
""" + look.BASE + """.choice{display:flex;flex-wrap:wrap;margin:2px 0 12px 1px}
.choice button{font:inherit;color:var(--ink);background:var(--surface);border:1px solid var(--axis);margin-left:-1px;padding:4px 14px;cursor:pointer}
.choice button:hover{background:var(--hover)}
.choice button[aria-pressed=true]{position:relative;background:var(--chosen);color:var(--accent);border-color:var(--accent)}
input[type=search]{font:inherit;color:var(--ink);background:var(--surface);border:1px solid var(--axis);border-radius:3px;padding:4px 10px;width:260px;max-width:100%}
.legend{display:flex;flex-wrap:wrap;gap:4px 16px;margin:10px 0;font-size:13px;color:var(--ink2)}
.legend span{display:inline-flex;align-items:center;gap:6px}
.legend svg{flex:none}
svg{display:block}
svg text{font:12px "Segoe UI",system-ui,-apple-system,Roboto,sans-serif;fill:var(--ink2);font-variant-numeric:tabular-nums}
svg text.name{fill:var(--ink);font-size:13px;stroke:var(--surface);stroke-width:4px;paint-order:stroke;stroke-linejoin:round;pointer-events:none}
svg text.group{fill:var(--ink2);font-weight:600;stroke:var(--surface);stroke-width:4px;paint-order:stroke;stroke-linejoin:round}
.dim{opacity:.22}
.row:focus,.mark:focus,.line:focus{outline:none}
.row:hover .hit,.row:focus .hit{fill:var(--line);opacity:.55}
.hit{fill:transparent}
.line{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.over,.line:focus{stroke-width:4}
.mark path{stroke:var(--surface);stroke-width:2;paint-order:stroke}
.mark:hover path,.mark:focus path{stroke:var(--ink)}
.tip{position:fixed;z-index:9;display:none;pointer-events:none;max-width:340px;background:var(--surface);color:var(--ink);font-size:13px;
border:1px solid var(--axis);padding:7px 10px;box-shadow:0 1px 4px rgba(0,0,0,.2)}
.tip div{display:flex;gap:8px;align-items:center;overflow-wrap:anywhere}
.tip i{flex:none;width:10px;height:10px}
.tip b{font-weight:600;white-space:nowrap;font-variant-numeric:tabular-nums}
.tip .now{background:var(--line)}
.scroll{overflow:auto;max-height:560px}
th{position:sticky;top:0;z-index:1}
td.n,th.n{text-align:right;white-space:nowrap}
td.t{min-width:90px;overflow-wrap:break-word}
details{margin:12px 0 0}
summary{cursor:pointer;color:var(--accent)}
dl{display:grid;grid-template-columns:minmax(120px,max-content) 1fr;gap:4px 18px;margin:8px 0}
dt{color:var(--ink2)}
dd{margin:0;overflow-wrap:anywhere}
@media print{.choice,.tip,input{display:none}section{break-inside:avoid}.scroll{max-height:none}}
"""

SCRIPT = r"""
(function () {
"use strict";
var D = JSON.parse(document.getElementById("numbers").textContent), T = D.texts, NS = "http://www.w3.org/2000/svg";
var S = D.samples, HUES = ["--c1", "--c2", "--c3", "--c4", "--c5", "--c6", "--c7", "--c8"];
var SHAPES = ["M-5,0a5,5 0 1,0 10,0a5,5 0 1,0 -10,0z", "M-4.6,-4.6h9.2v9.2h-9.2z", "M0,-5.8L5.6,4.2H-5.6z"];
function say(text, values) {
  return (T[text] || text).replace(/\{(\w+)\}/g, function (all, name) { return values && name in values ? values[name] : all; });
}
function number(value, digits) {      // as words.number writes them: one page, one way
  var text = value.toLocaleString("en-US", {minimumFractionDigits: digits || 0, maximumFractionDigits: digits || 0});
  return D.comma ? text.replace(/,/g, "\u00a0").replace(".", ",") : text;
}
function percent(share) { return number(100 * share, share > 0 && share < 0.001 ? 3 : 1) + D.percent; }
function fill(node, attributes, children) {
  Object.keys(attributes || {}).forEach(function (name) { node.setAttribute(name, attributes[name]); });
  [].concat(children === undefined ? [] : children).forEach(function (child) { node.append(child); });
  return node;
}
function make(tag, attributes, children) { return fill(document.createElement(tag), attributes, children); }
function svg(tag, attributes, children) { return fill(document.createElementNS(NS, tag), attributes, children); }
function hue(name) { return "var(" + name + ")"; }
var pen = document.createElement("canvas").getContext("2d");
function wide(text) { pen.font = "13px " + getComputedStyle(document.body).fontFamily; return pen.measureText(text).width; }
function fit(text, room) {
  if (wide(text) <= room) return text;
  while (text.length > 1 && wide(text + "\u2026") > room) text = text.slice(0, -1);
  return text + "\u2026";
}

var tip = document.body.appendChild(make("div", {"class": "tip", role: "status"}));
function line(value, name, colour, now) {
  var parts = colour ? [make("i", {style: "background:" + colour})] : [];
  return make("div", now ? {"class": "now"} : {}, parts.concat([make("b", {}, value), make("span", {}, name)]));
}
function show(lines, x, y) {
  tip.replaceChildren.apply(tip, lines);
  tip.style.display = "block";
  var box = tip.getBoundingClientRect();
  tip.style.left = Math.max(8, x + 16 + box.width > innerWidth ? x - box.width - 14 : x + 14) + "px";
  tip.style.top = Math.max(8, Math.min(y + 14, innerHeight - box.height - 8)) + "px";
}
function hide() { tip.style.display = "none"; }
function hover(node, lines) {
  node.setAttribute("tabindex", "0");
  node.addEventListener("pointermove", function (event) { show(lines(event), event.clientX, event.clientY); });
  node.addEventListener("focus", function () {
    var box = node.getBoundingClientRect();
    if (node.matches(":focus-visible")) show(lines(null), box.left + Math.min(box.width / 2, 300), box.bottom - 10);
  });
  node.addEventListener("pointerleave", hide);
  node.addEventListener("blur", hide);
}
addEventListener("scroll", hide, true);

var order = S.map(function (one, index) { return index; }).sort(function (a, b) {
  return S[a].control - S[b].control || D.groups.indexOf(S[a].group) - D.groups.indexOf(S[b].group) || a - b;
});
function heading(index) { return S[index].control ? say("Negative controls") : D.groups.length > 1 ? S[index].group || say("No group") : ""; }

function legend(place, parts, picture) {
  if (parts.length < 2) return;
  place.prepend(make("div", {"class": "legend"}, parts.map(function (part) {     // above: a chart of many samples is long
    var mark = svg("svg", {width: 14, height: 14, viewBox: "-7 -7 14 14"},
                   part.shape ? svg("path", {d: part.shape, fill: part.colour})
                              : svg("rect", {x: -6, y: -6, width: 12, height: 12, fill: part.colour}));
    var item = make("span", {}, [mark, part.name]);
    function only(on) {
      picture.querySelectorAll("[data-part]").forEach(function (node) {
        node.classList.toggle("dim", on && node.getAttribute("data-part") !== part.key);
      });
    }
    item.addEventListener("pointerenter", function () { only(true); });
    item.addEventListener("pointerleave", function () { only(false); });
    return item;
  })));
}

/* One bar for every sample, all as long; `values(sample)` are the shares of the parts. */
function bars(place, parts, values, title) {
  var many = order.length > 40, step = many ? 18 : 28, thick = many ? 12 : 18, width = place.clientWidth;
  var names = Math.min(width * 0.32, 230, Math.max.apply(null, S.map(function (one) { return wide(one.label); })) + 4);
  var left = names + 10, room = width - left - 14, y = 26, last = "", rows = [], picture;
  order.forEach(function (index) {
    var group = heading(index);
    if (group && group !== last) { rows.push(svg("text", {x: 0, y: y + 15, "class": "group"}, fit(group, width - 20))); y += 24; }
    last = group;
    var shares = values(index);
    var row = svg("g", {"class": "row", role: "img", "aria-label": S[index].label + ": " + parts.map(function (part, place) {
      return part.name + " " + percent(shares[place]); }).join(", ")});
    row.append(svg("rect", {"class": "hit", x: 0, y: y, width: width, height: step}));
    row.append(svg("text", {x: names, y: y + step / 2 + 4, "class": "name", "text-anchor": "end"}, fit(S[index].label, names)));
    var from = 0;
    shares.forEach(function (share, place) {
      var size = room * share, gap = size > 3 ? 1.5 : 0;
      if (size >= 0.4) row.append(svg("rect", {"data-part": parts[place].key, fill: parts[place].colour, x: left + room * from,
        y: y + (step - thick) / 2, width: size - gap, height: thick}));
      from += share;
    });
    hover(row, function (event) {
      var now = event && event.target.getAttribute("data-part");
      return [make("div", {}, make("b", {}, S[index].label))].concat(parts.map(function (part, place) {
        return line(percent(shares[place]), part.name, part.colour, part.key === now); }));
    });
    rows.push(row);
    y += step;
  });
  picture = svg("svg", {width: width, height: y + 4, role: "group", "aria-label": title});
  [0, 0.25, 0.5, 0.75, 1].forEach(function (share) {
    var x = Math.round(left + room * share) + 0.5;
    picture.append(svg("line", {x1: x, x2: x, y1: 20, y2: y, stroke: hue(share ? "--line" : "--axis")}));
    picture.append(svg("text", {x: x, y: 13, "text-anchor": share === 1 ? "end" : share ? "middle" : "start"}, number(100 * share) + D.percent));
  });
  rows.forEach(function (row) { picture.append(row); });
  place.replaceChildren(picture);
  legend(place, parts, picture);
}

function heat(share, digits) {
  return make("td", {"class": "n", style: "background:rgba(var(--heat)," + (0.55 * Math.min(1, Math.max(0, share))).toFixed(3) + ")"}, digits);
}

/* --- who is there -------------------------------------------------------------------------------------------------- */
var rank = D.rank;
function composition() {
  var taxa = D.ranks[rank], first = taxa.slice(0, HUES.length), all = S.map(function (one) { return one.counts.kept; });
  var parts = first.map(function (one, place) { return {key: "t" + place, name: one.name, colour: hue(HUES[place])}; });
  if (D.taxa[rank] > first.length) parts.push({key: "rest", name: say("the rest"), colour: hue("--rest")});
  bars(document.getElementById("bacteria"), parts, function (index) {
    var shares = first.map(function (one) { return all[index] ? one.reads[index] / all[index] : 0; });
    if (parts.length > first.length)
      shares.push(all[index] ? Math.max(0, 1 - first.reduce(function (sum, one) { return sum + one.reads[index]; }, 0) / all[index]) : 0);
    return shares;
  }, say("Reads"));
  var head = make("tr", {}, [make("th", {}, say(D.titles[rank]))]
    .concat(order.map(function (index) { return make("th", {"class": "n"}, S[index].label); })));
  document.getElementById("bacteria-table").replaceChildren(make("table", {}, [make("thead", {}, head), make("tbody", {}, taxa.map(function (one) {
    return make("tr", {}, [make("td", {"class": "t", title: one.path}, one.name)].concat(order.map(function (index) {
      var share = all[index] ? one.reads[index] / all[index] : 0;
      return heat(share, one.reads[index] ? percent(share) : "0"); })));
  }))]));
}

/* --- where the reads went ------------------------------------------------------------------------------------------ */
function steps() {
  bars(document.getElementById("reads"), D.parts.map(function (part, place) {
    return {key: "p" + place, name: say(part.name), colour: hue(HUES[place])};
  }), function (index) {
    return D.parts.map(function (part) {
      return part.keys.reduce(function (sum, key) { return sum + S[index].counts[key]; }, 0) / (S[index].counts.reads || 1); });
  }, say("Reads"));
}

/* --- how many kinds ------------------------------------------------------------------------------------------------ */
function ticks(most, count) {
  var step = Math.pow(10, Math.floor(Math.log(most / count) / Math.LN10)), found = [];
  step *= most / count / step >= 5 ? 5 : most / count / step >= 2 ? 2 : 1;
  for (var value = 0; value <= most * 1.0001; value += step) found.push(value);
  return found;
}
function grouped() { return D.groups.length > 1 && D.groups.length <= SHAPES.length * 3; }
function look(index) {
  var group = grouped() ? D.groups.indexOf(S[index].group) : 0;
  return {colour: hue(HUES[group % 3]), shape: SHAPES[Math.floor(group / 3)], key: "g" + group, name: S[index].group || say("No group")};
}
function groupLegend(place, picture) {
  if (grouped()) legend(place, D.groups.map(function (group) {
    return look(S.findIndex(function (one) { return one.group === group && !one.control; })); }), picture);
}
function curves() {
  var place = document.getElementById("curves"), shown = order.filter(function (index) { return S[index].curve.length; });
  if (!place || !shown.length) return;
  var lines = D.groups.length <= 3, width = place.clientWidth, few = shown.length <= 14, height = 340;
  var right = few ? Math.min(150, Math.max.apply(null, shown.map(function (index) { return wide(S[index].label); })) + 14) : 14;
  var left = 58, top = 14, bottom = 46, last = function (index) { return S[index].curve[S[index].curve.length - 1]; };
  var mostX = Math.max.apply(null, shown.map(function (index) { return last(index)[0]; }));
  var mostY = Math.max.apply(null, shown.map(function (index) { return last(index)[1]; })) * 1.05;
  function x(value) { return left + (width - left - right) * value / mostX; }
  function y(value) { return height - bottom - (height - bottom - top) * value / mostY; }
  var picture = svg("svg", {width: width, height: height, role: "group", "aria-label": say("ASVs")});
  ticks(mostY, 5).forEach(function (value) {
    picture.append(svg("line", {x1: left, x2: width - right, y1: y(value), y2: y(value), stroke: hue(value ? "--line" : "--axis")}));
    picture.append(svg("text", {x: left - 8, y: y(value) + 4, "text-anchor": "end"}, number(value)));
  });
  ticks(mostX, Math.max(2, Math.floor(width / 160))).forEach(function (value) {
    picture.append(svg("text", {x: x(value), y: height - bottom + 18, "text-anchor": "middle"}, number(value)));
  });
  picture.append(svg("text", {x: left, y: height - 6}, say("Reads")));
  if (D.depth) {
    picture.append(svg("line", {x1: x(D.depth), x2: x(D.depth), y1: top, y2: height - bottom, stroke: hue("--ink2"), "stroke-width": 1.5,
                                "stroke-dasharray": "6 4"}));
    var late = x(D.depth) > width / 2;
    picture.append(svg("text", {x: x(D.depth) + (late ? -6 : 6), y: height - bottom - 8, "text-anchor": late ? "end" : "start"},
                       say("compared at {count} reads", {count: number(D.depth)})));
  }
  var taken = [], paths = {};
  shown.slice().sort(function (a, b) { return last(b)[1] - last(a)[1]; }).forEach(function (index) {
    var style = lines ? look(index) : {colour: hue("--c1"), key: ""};
    var path = paths[index] = svg("path", {"class": "line", "data-part": style.key, stroke: style.colour, role: "img",
      "aria-label": S[index].label + ": " + number(last(index)[0]) + " " + say("Reads") + ", " + number(last(index)[1]) + " " + say("ASVs"),
      d: "M" + x(0) + "," + y(0) + S[index].curve.map(function (point) { return "L" + x(point[0]).toFixed(1) + "," + y(point[1]).toFixed(1); }).join("")});
    hover(path, function () { return tell(index, S[index].curve.length - 1); });
    picture.append(path);
  });
  /* a name at the end of a line, where no other line goes on and no other name stands */
  shown.slice().sort(function (a, b) { return last(b)[1] - last(a)[1]; }).forEach(function (index) {
    var from = x(last(index)[0]), end = y(last(index)[1]), text = fit(S[index].label, right - 10), size = wide(text);
    var free = few && taken.every(function (box) { return Math.abs(box[1] - end) >= 14 || box[0] + box[2] < from || box[0] > from + size; }) &&
      shown.every(function (other) {
        return other === index || S[other].curve.every(function (point) {
          return x(point[0]) < from - 4 || x(point[0]) > from + size + 30 || Math.abs(y(point[1]) - end) > 9; }) && (x(last(other)[0]) < from || Math.abs(level(other, last(index)[0]) - end) > 9);
      });
    if (!free) return;
    taken.push([from, end, size]);
    picture.append(svg("text", {x: from + 6, y: end + 4, "class": "name"}, text));
  });
  function level(index, reads) {  /* where a line is at so many reads */
    var before = [0, 0], found = last(index);
    S[index].curve.some(function (point) { if (point[0] < reads) { before = point; return false; } found = point; return true; });
    return y(before[1] + (found[1] - before[1]) * (reads - before[0]) / (found[0] - before[0] || 1));
  }
  function tell(index, at) {
    var point = S[index].curve[at];
    return [make("div", {}, make("b", {}, S[index].label)), line(number(point[1]), say("ASVs"), look(index).colour), line(number(point[0]), say("Reads"))];
  }
  picture.addEventListener("pointermove", function (event) {
    var box = picture.getBoundingClientRect(), best = [900, null, 0];
    shown.forEach(function (index) {
      S[index].curve.forEach(function (point, at) {
        var away = Math.pow(x(point[0]) - event.clientX + box.left, 2) + Math.pow(y(point[1]) - event.clientY + box.top, 2);
        if (away < best[0]) best = [away, index, at];
      });
      paths[index].classList.remove("over");
    });
    if (best[1] === null) return hide();
    paths[best[1]].classList.add("over");
    show(tell(best[1], best[2]), event.clientX, event.clientY);
  });
  picture.addEventListener("pointerleave", function () { shown.forEach(function (index) { paths[index].classList.remove("over"); }); hide(); });
  place.replaceChildren(picture);
  if (lines) groupLegend(place, picture);
}

/* --- how alike ----------------------------------------------------------------------------------------------------- */
var metric = "bray-curtis";
function map() {
  var place = document.getElementById("map");
  if (!place || !D.beta) return;
  var found = D.beta[metric], width = place.clientWidth, axes = [1, 2].map(function (number) {
    return say("Axis {number}: {share} of the differences", {number: number, share: percent(found.shares[number - 1] || 0)}); });
  axes = [axes[0] + " \u2192", "\u2191 " + axes[1]];
  var below = wide(axes[0]) + wide(axes[1]) + 30 > width ? 40 : 22;  /* the names of the axes: beside each other, or one below the other */
  var height = Math.min(460, Math.max(300, width * 0.6)) + below - 22, edge = {l: 26, r: 26, t: 20, b: below + 22};
  var points = found.places.map(function (point) { return [point[0] || 0, point[1] || 0]; });
  function span(axis) { var all = points.map(function (point) { return point[axis]; }); return [Math.min.apply(null, all), Math.max.apply(null, all)]; }
  var one = span(0), two = span(1);
  /* a step is as long on both axes, or near and far would mean nothing */
  var unit = Math.min((width - edge.l - edge.r - 90) / (one[1] - one[0] || 1e-9), (height - edge.t - edge.b) / (two[1] - two[0] || 1e-9));
  function x(value) { return width / 2 + unit * (value - (one[0] + one[1]) / 2); }
  function y(value) { return edge.t + (height - edge.t - edge.b) / 2 - unit * (value - (two[0] + two[1]) / 2); }
  var picture = svg("svg", {width: width, height: height, role: "group", "aria-label": say(D.metrics[metric])});
  picture.append(svg("rect", {x: 0.5, y: 0.5, width: width - 1, height: height - below, fill: "none", stroke: hue("--line")}));
  if (x(0) > 0 && x(0) < width) picture.append(svg("line", {x1: x(0), x2: x(0), y1: 1, y2: height - below, stroke: hue("--line")}));
  if (y(0) > 0 && y(0) < height - below) picture.append(svg("line", {x1: 1, x2: width - 1, y1: y(0), y2: y(0), stroke: hue("--line")}));
  picture.append(svg("text", {x: width - 4, y: height - 6, "text-anchor": "end"}, axes[0]));
  picture.append(svg("text", {x: 4, y: height - below + 16}, axes[1]));
  var taken = points.map(function (point) { return [x(point[0]) - 6, y(point[1]) - 6, x(point[0]) + 6, y(point[1]) + 6]; });
  D.compared.forEach(function (index, at) {
    var style = look(index), left = x(points[at][0]), top = y(points[at][1]), text = fit(S[index].label, 110), size = wide(text);
    var mark = svg("g", {"class": "mark", "data-part": style.key, role: "img", "aria-label": S[index].label + (S[index].group ? ", " + S[index].group : ""),
                         transform: "translate(" + left + "," + top + ")"}, [svg("circle", {r: 13, "class": "hit"}), svg("path", {d: style.shape, fill: style.colour})]);
    hover(mark, function () {
      return [make("div", {}, make("b", {}, S[index].label))].concat(grouped() ? [make("div", {}, S[index].group || say("No group"))] : [])
        .concat([line(number(S[index].alpha.observed, 1), say("ASVs"))]);
    });
    picture.append(mark);
    [[9, 0], [-9 - size, 0], [-size / 2, -14], [-size / 2, 14]].some(function (move) {
      var box = [left + move[0], top + move[1] - 7, left + move[0] + size, top + move[1] + 7];
      if (box[0] < 2 || box[2] > width - 2 || box[1] < 2 || box[3] > height - below - 2 ||
          taken.some(function (other) { return box[0] < other[2] && box[2] > other[0] && box[1] < other[3] && box[3] > other[1]; })) return false;
      taken.push(box);
      picture.append(svg("text", {x: box[0], y: top + move[1] + 4, "class": "name", "data-part": style.key}, text));
      return true;
    });
  });
  place.replaceChildren(picture);
  groupLegend(place, picture);
  var table = document.getElementById("distances");
  if (table) table.replaceChildren(make("table", {}, [make("thead", {}, make("tr", {}, [make("th", {}, "")].concat(D.compared.map(function (index) {
    return make("th", {"class": "n"}, S[index].label); })))), make("tbody", {}, D.compared.map(function (index, row) {
    return make("tr", {}, [make("td", {"class": "t"}, S[index].label)].concat(found.distances[row].map(function (value) { return heat(value, number(value, 2)); })));
  }))]));
  document.querySelectorAll("[data-test]").forEach(function (node) { node.hidden = node.getAttribute("data-test") !== metric; });
}

function choose(name, chosen, use) {
  document.querySelectorAll("[data-" + name + "]").forEach(function (button) {
    button.addEventListener("click", function () { use(button.getAttribute("data-" + name)); mark(); });
  });
  function mark() {
    document.querySelectorAll("[data-" + name + "]").forEach(function (button) {
      button.setAttribute("aria-pressed", button.getAttribute("data-" + name) === chosen()); });
  }
  mark();
}
choose("rank", function () { return rank; }, function (value) { rank = value; composition(); });
choose("metric", function () { return metric; }, function (value) { metric = value; map(); });
var find = document.getElementById("find");
if (find) find.addEventListener("input", function () {
  var wanted = find.value.trim().toLowerCase();
  document.querySelectorAll("#asvs tbody tr").forEach(function (row) { row.hidden = wanted !== "" && row.textContent.toLowerCase().indexOf(wanted) < 0; });
});
function draw() { hide(); composition(); steps(); curves(); map(); }
var before = innerWidth, waiting;
addEventListener("resize", function () {
  if (innerWidth === before) return;
  before = innerWidth;
  clearTimeout(waiting);
  waiting = setTimeout(draw, 120);
});
draw();
})();
"""


def page(data: dict, language: str = "en") -> str:
    """The page. `data` is what analysis.py puts together: the gene, samples, ranks, asvs, controls, beta, tests, notes, how."""
    def say(text: str, **values) -> str:
        return html.escape(Text(text, **values).shown(language))

    def show(value: float, digits: int = 0) -> str:
        return html.escape(number(value, digits, language))

    def share(part: int, whole: int, digits: int = 1) -> str:
        return html.escape(percent(100 * part / whole, digits, language)) if whole else "–"

    def table(titles: list[tuple[str, bool]], rows: list[list[str]], name: str = "") -> str:
        """Titles and cells are HTML already; True: a column of numbers."""
        kinds = [(' class="n"', ' class="n"') if right else ("", ' class="t"') for _, right in titles]
        head = "".join(f"<th{kind}>{title}</th>" for (kind, _), (title, _) in zip(kinds, titles))
        body = "".join("<tr>" + "".join(f"<td{kind}>{cell}</td>" for (_, kind), cell in zip(kinds, row)) + "</tr>" for row in rows)
        return f'<div class="scroll"{f" id={chr(34)}{name}{chr(34)}" if name else ""}><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'

    def called(name: str | Text) -> str:
        return name.shown(language) if isinstance(name, Text) else name

    samples, total = data["samples"], sum(sample["counts"]["reads"] for sample in data["samples"])
    unit = say("Read pairs") if data["paired"] else say("Reads")
    facts = [(say("Samples"), show(len(samples))), (unit, show(total)),
             (say("Kept"), share(sum(sample["counts"]["kept"] for sample in samples), total)), (say("ASVs"), show(data["asv_count"])),
             (say("Genera"), show(data["genera"]))]
    ranks = list(data["ranks"])
    parts = [f'<h1>{html.escape(data["name"])}</h1>', f'<p class="sub">{html.escape(data["subtitle"])}</p>',
             '<div class="numbers">' + "".join(f"<div><b>{value}</b>{title}</div>" for title, value in facts) + "</div>"]
    if data["notes"]:
        parts.append('<div class="note">' + "".join(f"<p>{html.escape(note.shown(language))}</p>" for note in data["notes"]) + "</div>")
    parts.append("<noscript><p>" + say("The charts need JavaScript; the tables of the folder hold the same numbers.") + "</p></noscript>")

    parts.append(_section(html.escape(data["gene"].title.shown(language)),
        say("Each bar is one sample; the parts are shares of its kept reads. The most frequent have a colour, the others are together."),
        '<div class="choice">' + "".join(f'<button type="button" data-rank="{rank}">{say(RANK_TITLES[rank])}</button>' for rank in ranks)
        + "</div>", '<div id="bacteria"></div>',
        f'<p class="hint">{say("SILVA adds --other to the name of a group for sequences that it counts to the group, but that stand apart from the branch with its type strain.")}</p>'
        if any("--other" in str(name) for rows in data["ranks"].values() for name, *_ in rows[:SHOWN_TAXA]) else "",
        f'<p class="hint"><a href="krona.html">{say("The same as a Krona chart, sample by sample")}</a></p>' if data["krona"] else "",
        f'<details><summary>{say("The numbers")}</summary><div class="scroll" id="bacteria-table"></div>'
        f'<p class="hint">{say("The most frequent only; all are in the folder {folder}.", folder="taxa")}</p></details>'))

    account = [("reads", unit), ("primers", say("with primers")), ("merged", say("merged")), ("good", say("good enough")),
               *([("region", say("with the ITS region"))] if data["region"] else []), ("asvs", say("in ASVs")), ("kept", say("kept"))]
    parts.append(_section(say("Where the reads went"),
        say("Each bar is all reads of a sample: how many were kept and at which step the others left."), '<div id="reads"></div>',
        f"<details><summary>{say('The numbers')}</summary>" + table([(say("Sample"), False), *((title, True) for _, title in account),
                                                                      (say("kept") + ", %", True)],
            [[html.escape(sample["label"]), *(show(sample["counts"][key]) for key, _ in account),
              share(sample["counts"]["kept"], sample["counts"]["reads"])] for sample in samples]) + "</details>"))

    compared = [samples[place] for place in data["compared"]]
    kinds = [say("How many ASVs are to be expected in so many reads (rarefaction). Where a line still rises, more reads would have found more."),
             '<div id="curves"></div>']
    if data["depth"]:
        kinds += [f'<p>{say("The samples are compared at one number of reads, or the one with more would seem richer: {count} reads were drawn from each, {draws} times, and the table has the averages.", count=data["depth"], draws=data["draws"])}</p>',
                  table([(say("Sample"), False), (say("Group"), False), ("ASVs", True), (say("Shannon"), True), (say("Simpson"), True), (say("Evenness"), True)],
                        [[html.escape(sample["label"]), html.escape(sample["group"]), show(sample["alpha"]["observed"], 1),
                          *(show(sample["alpha"][key], 3) for key in ("shannon", "simpson", "evenness"))] for sample in compared]),
                  f'<p class="hint">{say("Shannon grows with the number of ASVs and with how even they are. Simpson is the chance that two reads are of different ASVs. Evenness is 1 when all ASVs are equally frequent.")}</p>']
    parts.append(_section(say("How diverse each sample is (alpha diversity)"), *kinds))

    if data["beta"]:
        alike = [say("Samples that lie near each other have similar communities."),
                 '<div class="choice">' + "".join(f'<button type="button" data-metric="{name}">{say(title)}</button>' for name, title in METRICS.items())
                 + "</div>", '<div id="map"></div>', *(_test(name, found, say, language) for name, found in data["tests"].items())]
        if data["tests"]:
            alike.append(f'<p class="hint">{say("p is the share of all ways to divide these samples into such groups that part them at least as well. A small p can also come from one group being more varied than the other.")}</p>')
        if len(compared) <= SHOWN_DISTANCES:
            alike.append(f'<details><summary>{say("The distances: 0 is the same, 1 has nothing in common")}</summary><div class="scroll" id="distances"></div></details>')
        parts.append(_section(say("How alike the samples are (beta diversity)"), *alike))

    if data["controls"] and not data["controls"]["rows"]:
        parts.append(_section(say("Negative controls"), say("No ASV has a read in the controls: nothing was found in them.")))
    elif data["controls"]:
        rows = data["controls"]["rows"]      # all of them: a finding left out of this table is one unseen
        parts.append(_section(say("Negative controls"),
            say("What was found in the controls. An ASV found more often there than in the samples came rather from the reagents or the air."),
            table([("ASV", False), (say("Name"), False), *((html.escape(label), True) for label in data["controls"]["labels"]),
                   (say("Samples with it"), True), (say("Largest share in a sample"), True), (say("More often in the controls"), False)],
                  [[name, html.escape(taxon), *(show(count) for count in reads), show(others), share(*largest, 2), say("yes") if marked else say("no")]
                   for name, taxon, reads, others, largest, marked in rows])))

    asvs = data["asvs"][:SHOWN_ASVS]
    near = any(nearest for *_, nearest in asvs)

    def nearest_of(alike: float, name: str, species: int) -> str:
        alike = percent(alike, 2, language)
        return say("{name} ({share}); species as near: {count}", name=name, share=alike, count=species) if species > 1 else html.escape(f"{name} ({alike})")
    parts.append(_section(say("The ASVs"), say("An ASV is one exact sequence, freed from the errors of the sequencer. Here are the most frequent {count} of {total}.",
                                             count=len(asvs), total=data["asv_count"]),
        f'<p><input type="search" id="find" placeholder="{say("Find in the table")}" aria-label="{say("Find in the table")}"></p>',
        table([("ASV", False), (say("Name"), False), (say("Rank"), False), (say("Next name, not sure (support)"), False),
               *([(say("Nearest in the reference"), False)] if near else []), (say("Reads"), True), (say("Samples"), True)],
              [[name, f'<span title="{html.escape(path)}">{html.escape(taxon)}</span>', say(RANK_TITLES[rank]) if rank else "",
                f"{say(RANK_TITLES[guess[0]])}: {html.escape(guess[1])} ({show(guess[2], 2)})" if guess else "",
                *([nearest_of(*nearest) if nearest else ""] if near else []), show(reads), show(there)]
               for name, taxon, path, rank, guess, reads, there, nearest in asvs], "asvs")))

    parts.append(_section(say("How it was done"), "<dl>" + "".join(
        f"<dt>{html.escape(title.shown(language))}</dt><dd>{html.escape(value.shown(language) if isinstance(value, Text) else value)}</dd>"
        for title, value in data["how"]) + "</dl>", "".join(f'<p class="hint">{html.escape(text.shown(language))}</p>' for text in data["gene"].limits),
        f'<p class="hint">{say("Please cite:")} ' + html.escape("; ".join([*CITATIONS.values(), *(CITED_FOR_THE_REGION if data["region"] else ()), *data["cite"]]))
        + "</p>"))

    numbers = {"comma": language in DECIMAL_COMMA, "percent": percent_sign(language), "texts": {text: Text(text).shown(language) for text in SCRIPT_TEXTS}, "metrics": METRICS,
               "samples": [{key: sample[key] for key in ("label", "group", "control", "counts", "curve", "alpha")} for sample in samples],
               "groups": data["groups"], "parts": [{"name": title if data["paired"] else ONE_FILE.get(title, title), "keys": keys}
                                                   for keys, title in data["parts"]],
               "rank": "genus" if "genus" in ranks else ranks[-1] if ranks else "", "titles": {rank: RANK_TITLES[rank] for rank in ranks},
               "ranks": {rank: [{"name": called(name), "path": path, "reads": reads} for name, path, reads in rows[:SHOWN_TAXA]]
                         for rank, rows in data["ranks"].items()}, "taxa": {rank: len(rows) for rank, rows in data["ranks"].items()},
               "depth": data["depth"], "compared": data["compared"], "beta": data["beta"]}
    return (f'<!doctype html>\n<html lang="{html.escape(language, quote=True)}">\n<head>\n<meta charset="utf-8">\n'
            '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
            f'<title>{html.escape(data["name"])} — {NAME}</title>\n<style>{STYLE}</style>\n</head>\n<body>\n<main>\n' + "\n".join(parts)
            + f'\n</main>\n<script type="application/json" id="numbers">{embed_json(numbers)}</script>\n<script>{SCRIPT}</script>\n</body>\n</html>\n')


def _section(title: str, lead: str, *inside: str) -> str:
    return f"<section>\n<h2>{title}</h2>\n<p>{lead}</p>\n" + "\n".join(text for text in inside if text) + "\n</section>"


def _test(name: str, found: dict, say: Callable[..., str], language: str) -> str:
    groups, digits = [f"{group} ({count})" for group, count in found["groups"].items()], 3 if found["least"] >= 0.001 else 5
    return (f'<p data-test="{name}">' + say("The groups {groups} account for {share} of the differences between the samples: PERMANOVA, "
                                            "pseudo-F = {f}, p = {p}.", groups=groups, share=percent(100 * found["r2"], 1, language),
                                            f=(found["f"], 2) if found["f"] < 1e9 else "∞", p=(found["p"], digits)) + " "
            + (say("All {count} ways were tried.", count=found["permutations"]) if found["exact"] else
               say("{count} ways were drawn at random.", count=found["permutations"])) + " "
            + say("With these samples p cannot be below {least}.", least=(found["least"], digits)) + "</p>")
