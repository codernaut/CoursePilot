/* Flowchart renderer (window.FlowChart): a small Mermaid-like subset drawn as an inline SVG.

   Grammar (one statement per line, or separated by ";"; an optional first line "flowchart TD" /
   "graph TD" is ignored; the layout is always top to bottom):
     A[box text]        a box            B{decision}      a diamond
     C((start or end))  a rounded pill   D(rounded)       also a pill
     A --> B            an edge          A -- yes --> B   an edge with a label (also A -->|yes| B)
     A --> B --> C      chains are fine; a bare id such as "A" refers to a node defined elsewhere.
   At most MAX_NODES nodes. Anything that does not parse makes render() return null, and the
   caller shows the source as plain preformatted text.

   Layout: longest-path layering (back edges of cycles are ignored for the layering and drawn at
   the side), dummy waypoints for edges that span several layers, barycentre ordering inside each
   layer, then x positions relaxed towards the neighbours without overlaps. Edges are elbow lines
   with arrowheads. Everything is created with createElementNS / setAttribute / textContent (no
   markup parsing, no style attributes; colours come from CSS classes, see app.css).

   Accessibility: the figure has role="img" with an aria-label that summarises the steps, and a
   visually hidden ordered list of the edges for screen readers. */
(function () {
  "use strict";

  var NS = "http://www.w3.org/2000/svg";
  var MAX_NODES = 30;
  var MAX_EDGES = 80;
  var MAX_LINE = 500;     // longer statements are not a flowchart (keeps every regex test cheap)
  var CHAR_W = 7.1;       // approximate width of a 13px character
  var LINE_H = 16;
  var WRAP_AT = 22;       // characters per line inside a box
  var PAD_X = 14;
  var PAD_Y = 9;
  var GAP_X = 30;
  var GAP_Y = 54;
  var MARGIN = 16;
  var uid = 0;

  function svgEl(tag, attrs) {
    var node = document.createElementNS(NS, tag);
    Object.keys(attrs || {}).forEach(function (key) { node.setAttribute(key, String(attrs[key])); });
    return node;
  }

  /* ---------------------------------------------------------------- parsing */

  function parse(source) {
    var nodes = Object.create(null);  // ids come from the model: no prototype keys (__proto__ ...)
    var order = [];
    var edges = [];
    var failed = false;

    function ensure(id, label, shape) {
      var node = nodes[id];
      if (!node) {
        node = { id: id, label: id, shape: "box", defined: false };
        nodes[id] = node;
        order.push(node);
      }
      if (label !== null && label !== undefined) {
        node.label = label.replace(/^"(.*)"$/, "$1").trim() || id;
        node.shape = shape;
        node.defined = true;
      }
      return node;
    }

    function parseNode(text, pos) {
      var m = /^([A-Za-z0-9_][A-Za-z0-9_-]*)/.exec(text.slice(pos));
      if (!m) { return null; }
      var id = m[1];
      // an id must not swallow the dashes of an arrow ("A-->B")
      var dash = id.indexOf("--");
      if (dash !== -1) { id = id.slice(0, dash); }
      pos += id.length;
      var rest = text.slice(pos);
      var label = null;
      var shape = "box";
      var end;
      if (rest.indexOf("((") === 0) {
        end = rest.indexOf("))");
        if (end < 0) { return null; }
        label = rest.slice(2, end); shape = "pill"; pos += end + 2;
      } else if (rest.charAt(0) === "(") {
        end = rest.lastIndexOf(")");
        var arrow = rest.indexOf("-->");
        if (arrow !== -1) { end = rest.lastIndexOf(")", arrow); }
        if (end < 1) { return null; }
        label = rest.slice(1, end); shape = "pill"; pos += end + 1;
      } else if (rest.charAt(0) === "[") {
        end = rest.indexOf("]");
        if (end < 0) { return null; }
        label = rest.slice(1, end); shape = "box"; pos += end + 1;
      } else if (rest.charAt(0) === "{") {
        end = rest.indexOf("}");
        if (end < 0) { return null; }
        label = rest.slice(1, end); shape = "diamond"; pos += end + 1;
      }
      return { node: ensure(id, label, shape), pos: pos };
    }

    function parseStatement(text) {
      var pos = 0;
      var previous = null;
      var label = "";
      for (;;) {
        while (text.charAt(pos) === " ") { pos += 1; }
        var parsed = parseNode(text, pos);
        if (!parsed) { return false; }
        pos = parsed.pos;
        if (previous) { edges.push({ from: previous, to: parsed.node, label: label }); }
        while (text.charAt(pos) === " ") { pos += 1; }
        if (pos >= text.length) { return true; }
        var rest = text.slice(pos);
        var m;
        if (rest.indexOf("-->") === 0) {
          pos += 3;
          label = "";
          m = /^\s*\|([^|]*)\|/.exec(text.slice(pos));
          if (m) { label = m[1].trim(); pos += m[0].length; }
        } else if (rest.indexOf("--") === 0 && rest.charAt(2) !== ">" && rest.indexOf("-->", 2) !== -1) {
          var close = rest.indexOf("-->", 2);
          label = rest.slice(2, close).trim();
          pos += close + 3;
        } else {
          return false;
        }
        previous = parsed.node;
      }
    }

    var lines = String(source).replace(/\r\n?/g, "\n").split(/\n|;/);
    for (var i = 0; i < lines.length; i += 1) {
      var line = lines[i].trim();
      if (line.length > MAX_LINE) { failed = true; break; }
      if (!line || line.indexOf("%%") === 0) { continue; }
      if (/^(flowchart|graph)(\s+[A-Za-z]{2})?$/i.test(line)) { continue; }
      if (!parseStatement(line)) { failed = true; break; }
      if (order.length > MAX_NODES || edges.length > MAX_EDGES) { failed = true; break; }
    }
    if (failed || !order.length || !edges.length) { return null; }
    return { nodes: order, edges: edges };
  }

  /* ---------------------------------------------------------------- sizing */

  function wrapLabel(label) {
    var words = label.split(/\s+/);
    var lines = [];
    var current = "";
    words.forEach(function (word) {
      while (word.length > WRAP_AT + 4) {
        if (current) { lines.push(current); current = ""; }
        lines.push(word.slice(0, WRAP_AT));
        word = word.slice(WRAP_AT);
      }
      if (!current) { current = word; }
      else if ((current + " " + word).length <= WRAP_AT) { current += " " + word; }
      else { lines.push(current); current = word; }
    });
    if (current) { lines.push(current); }
    return lines.slice(0, 6);
  }

  function size(node) {
    node.lines = wrapLabel(node.label);
    var longest = node.lines.reduce(function (n, l) { return Math.max(n, l.length); }, 1);
    var textW = longest * CHAR_W;
    var textH = node.lines.length * LINE_H;
    if (node.shape === "diamond") {
      node.w = Math.max(96, (textW + 2 * PAD_X) * 1.5);
      node.h = Math.max(54, (textH + 2 * PAD_Y) * 1.7);
    } else {
      node.w = Math.max(70, textW + 2 * PAD_X);
      node.h = Math.max(34, textH + 2 * PAD_Y);
    }
  }

  /* ---------------------------------------------------------------- layout */

  function layout(graph) {
    var nodes = graph.nodes;
    nodes.forEach(size);
    var out = Object.create(null);
    nodes.forEach(function (n) { out[n.id] = []; });
    graph.edges.forEach(function (e) { out[e.from.id].push(e); });

    // back edges (cycles) by DFS colouring; they are ignored for the layering
    var color = Object.create(null);
    graph.edges.forEach(function (e) { e.back = false; });
    function visit(node) {
      color[node.id] = 1;
      out[node.id].forEach(function (e) {
        if (e.to === e.from) { e.back = true; return; }
        if (color[e.to.id] === 1) { e.back = true; }
        else if (!color[e.to.id]) { visit(e.to); }
      });
      color[node.id] = 2;
    }
    nodes.forEach(function (n) { if (!color[n.id]) { visit(n); } });

    var forward = graph.edges.filter(function (e) { return !e.back; });
    var indegree = Object.create(null);
    nodes.forEach(function (n) { indegree[n.id] = 0; n.layer = 0; });
    forward.forEach(function (e) { indegree[e.to.id] += 1; });
    var queue = nodes.filter(function (n) { return indegree[n.id] === 0; });
    var seen = 0;
    while (queue.length) {
      var current = queue.shift();
      seen += 1;
      forward.forEach(function (e) {
        if (e.from !== current) { return; }
        e.to.layer = Math.max(e.to.layer, current.layer + 1);
        indegree[e.to.id] -= 1;
        if (indegree[e.to.id] === 0) { queue.push(e.to); }
      });
    }
    if (seen !== nodes.length) { return null; }  // cannot happen once back edges are removed

    // dummy waypoints for edges that span more than one layer
    var layers = [];
    function put(item) {
      (layers[item.layer] = layers[item.layer] || []).push(item);
    }
    nodes.forEach(put);
    var routes = [];
    forward.forEach(function (e) {
      var chain = [e.from];
      for (var l = e.from.layer + 1; l < e.to.layer; l += 1) {
        var dummy = { dummy: true, layer: l, w: 10, h: 10, id: "~" + routes.length + "_" + l };
        chain.push(dummy);
        put(dummy);
      }
      chain.push(e.to);
      routes.push({ edge: e, chain: chain });
    });
    layers = layers.filter(Boolean);
    layers.forEach(function (row, index) { row.forEach(function (item) { item.layer = index; }); });

    // barycentre ordering: a few sweeps down and up
    function neighbours(item, direction) {
      var list = [];
      routes.forEach(function (r) {
        for (var i = 0; i < r.chain.length - 1; i += 1) {
          if (direction === "up" && r.chain[i + 1] === item) { list.push(r.chain[i]); }
          if (direction === "down" && r.chain[i] === item) { list.push(r.chain[i + 1]); }
        }
      });
      return list;
    }
    layers.forEach(function (row) { row.forEach(function (item, i) { item.order = i; }); });
    function sweep(rowIndex, direction) {
      var row = layers[rowIndex];
      row.forEach(function (item) {
        var around = neighbours(item, direction);
        item.bary = around.length
          ? around.reduce(function (s, n) { return s + n.order; }, 0) / around.length
          : item.order;
      });
      row.sort(function (a, b) { return a.bary - b.bary || a.order - b.order; });
      row.forEach(function (item, i) { item.order = i; });
    }
    for (var pass = 0; pass < 3; pass += 1) {
      for (var d = 1; d < layers.length; d += 1) { sweep(d, "up"); }
      for (var u = layers.length - 2; u >= 0; u -= 1) { sweep(u, "down"); }
    }

    // y: layer heights
    var y = MARGIN;
    layers.forEach(function (row) {
      var height = row.reduce(function (m, item) { return Math.max(m, item.h); }, 0);
      row.forEach(function (item) { item.y = y + (height - item.h) / 2; item.cy = y + height / 2; });
      y += height + GAP_Y;
    });
    var totalH = y - GAP_Y + MARGIN;

    // x: start centred, then relax towards the neighbours without overlapping
    var rowWidths = layers.map(function (row) {
      return row.reduce(function (s, item) { return s + item.w; }, 0) + GAP_X * (row.length - 1);
    });
    var widest = Math.max.apply(null, rowWidths);
    layers.forEach(function (row, index) {
      var x = MARGIN + (widest - rowWidths[index]) / 2;
      row.forEach(function (item) { item.x = x; x += item.w + GAP_X; });
    });
    function centre(item) { return item.x + item.w / 2; }
    function separate(row) {
      for (var i = 1; i < row.length; i += 1) {
        var min = row[i - 1].x + row[i - 1].w + GAP_X;
        if (row[i].x < min) { row[i].x = min; }
      }
    }
    for (var relax = 0; relax < 6; relax += 1) {
      var direction = relax % 2 === 0 ? "up" : "down";
      var rows = direction === "up" ? layers.slice(1) : layers.slice(0, -1).reverse();
      rows.forEach(function (row) {
        row.forEach(function (item) {
          var around = neighbours(item, direction);
          if (!around.length) { return; }
          var mean = around.reduce(function (s, n) { return s + centre(n); }, 0) / around.length;
          item.x = mean - item.w / 2;
        });
        row.sort(function (a, b) { return a.x - b.x; });
        separate(row);
      });
    }
    var minX = Infinity;
    var maxX = -Infinity;
    layers.forEach(function (row) {
      row.forEach(function (item) {
        minX = Math.min(minX, item.x);
        maxX = Math.max(maxX, item.x + item.w);
      });
    });
    var shift = MARGIN - minX;
    layers.forEach(function (row) { row.forEach(function (item) { item.x += shift; }); });
    maxX += shift;

    var backEdges = graph.edges.filter(function (e) { return e.back; });
    return {
      layers: layers, routes: routes, backEdges: backEdges,
      width: maxX + MARGIN + backEdges.length * 18 + (backEdges.length ? 12 : 0), height: totalH,
      sideX: maxX + 18
    };
  }

  /* ---------------------------------------------------------------- drawing */

  function elbow(points, x0, y0, x1, y1) {
    if (Math.abs(x0 - x1) < 0.5) { points.push([x1, y1]); return; }
    var mid = (y0 + y1) / 2;
    points.push([x0, mid], [x1, mid], [x1, y1]);
  }

  function pathOf(points) {
    return points.map(function (p, i) {
      return (i ? "L" : "M") + Math.round(p[0] * 10) / 10 + " " + Math.round(p[1] * 10) / 10;
    }).join(" ");
  }

  function drawNode(parent, node) {
    var group = svgEl("g", { "class": "flow-node flow-" + node.shape });
    var cx = node.x + node.w / 2;
    var cy = node.y + node.h / 2;
    var shape;
    if (node.shape === "diamond") {
      shape = svgEl("polygon", {
        points: [cx, node.y, node.x + node.w, cy, cx, node.y + node.h, node.x, cy].join(" ")
      });
    } else {
      shape = svgEl("rect", {
        x: node.x, y: node.y, width: node.w, height: node.h,
        rx: node.shape === "pill" ? node.h / 2 : 8, ry: node.shape === "pill" ? node.h / 2 : 8
      });
    }
    group.appendChild(shape);
    var text = svgEl("text", { "class": "flow-text", "text-anchor": "middle" });
    var top = cy - ((node.lines.length - 1) * LINE_H) / 2;
    node.lines.forEach(function (line, i) {
      var tspan = svgEl("tspan", { x: cx, y: top + i * LINE_H, "dominant-baseline": "central" });
      tspan.textContent = line;
      text.appendChild(tspan);
    });
    group.appendChild(text);
    parent.appendChild(group);
  }

  function drawLabel(parent, label, x, y) {
    if (!label) { return; }
    var text = svgEl("text", { "class": "flow-edge-label", x: x, y: y, "text-anchor": "middle" });
    text.textContent = label.length > 28 ? label.slice(0, 27) + "…" : label;
    parent.appendChild(text);
  }

  function draw(graph, geometry, markerId) {
    var width = Math.ceil(geometry.width);
    var height = Math.ceil(geometry.height);
    var svg = svgEl("svg", {
      "class": "flow-svg", viewBox: "0 0 " + width + " " + height, width: width, height: height,
      role: "img", focusable: "false"
    });
    var defs = svgEl("defs");
    var marker = svgEl("marker", {
      id: markerId, viewBox: "0 0 10 10", refX: 9, refY: 5, markerWidth: 8, markerHeight: 8,
      orient: "auto-start-reverse"
    });
    marker.appendChild(svgEl("path", { d: "M0 0 L10 5 L0 10 z", "class": "flow-arrowhead" }));
    defs.appendChild(marker);
    svg.appendChild(defs);

    var edgeLayer = svgEl("g", { "class": "flow-edges" });
    svg.appendChild(edgeLayer);
    geometry.routes.forEach(function (route) {
      var chain = route.chain;
      var first = chain[0];
      var points = [[first.x + first.w / 2, first.y + first.h]];
      var labelAt = null;
      for (var i = 1; i < chain.length; i += 1) {
        var from = points[points.length - 1];
        var to = chain[i];
        var targetY = to.dummy ? to.cy : to.y;
        var targetX = to.x + to.w / 2;
        elbow(points, from[0], from[1], targetX, targetY);
        if (!labelAt) { labelAt = [Math.max(from[0], targetX) - Math.abs(from[0] - targetX) / 2, (from[1] + targetY) / 2]; }
        if (to.dummy) { points.push([targetX, to.y + to.h]); }
      }
      var path = svgEl("path", {
        d: pathOf(points), "class": "flow-edge", "marker-end": "url(#" + markerId + ")", fill: "none"
      });
      edgeLayer.appendChild(path);
      if (labelAt) {
        var sourceX = first.x + first.w / 2;
        var onVertical = Math.abs(labelAt[0] - sourceX) < 1 || points.length < 3;
        drawLabel(edgeLayer, route.edge.label, onVertical ? labelAt[0] + 4 : labelAt[0], labelAt[1] - 5);
      }
    });
    geometry.backEdges.forEach(function (edge, index) {
      var x = geometry.sideX + index * 18;
      var a = edge.from;
      var b = edge.to;
      var points = [
        [a.x + a.w, a.y + a.h / 2], [x, a.y + a.h / 2], [x, b.y + b.h / 2], [b.x + b.w, b.y + b.h / 2]
      ];
      edgeLayer.appendChild(svgEl("path", {
        d: pathOf(points), "class": "flow-edge flow-edge-back", "marker-end": "url(#" + markerId + ")",
        fill: "none"
      }));
      drawLabel(edgeLayer, edge.label, x - 2, (a.y + b.y) / 2 + a.h / 2 - 4);
    });

    var nodeLayer = svgEl("g", { "class": "flow-nodes" });
    svg.appendChild(nodeLayer);
    geometry.layers.forEach(function (row) {
      row.forEach(function (item) { if (!item.dummy) { drawNode(nodeLayer, item); } });
    });
    return svg;
  }

  /* ---------------------------------------------------------------- public */

  function describe(graph, geometry) {
    var labels = [];
    geometry.layers.forEach(function (row) {
      row.forEach(function (item) { if (!item.dummy) { labels.push(item.label); } });
    });
    var text = "Flowchart with " + graph.nodes.length + " steps: " + labels.join(", then ") + ".";
    return text.length > 400 ? text.slice(0, 399) + "…" : text;
  }

  function render(source) {
    var graph;
    var geometry;
    try {
      graph = parse(source);
      if (!graph) { return null; }
      geometry = layout(graph);
      if (!geometry) { return null; }
      uid += 1;
      var markerId = "flow-arrow-" + uid;
      var svg = draw(graph, geometry, markerId);
      var summary = describe(graph, geometry);
      svg.setAttribute("aria-label", summary);
      var title = svgEl("title");
      title.textContent = summary;
      svg.insertBefore(title, svg.firstChild);

      var figure = document.createElement("figure");
      figure.className = "flowchart";
      var scroller = document.createElement("div");
      scroller.className = "flowchart-scroll";
      scroller.appendChild(svg);
      figure.appendChild(scroller);

      var steps = document.createElement("ol");
      steps.className = "visually-hidden";
      graph.edges.forEach(function (edge) {
        var li = document.createElement("li");
        li.textContent = edge.from.label + (edge.label ? ", " + edge.label + ": " : " to ") + edge.to.label;
        steps.appendChild(li);
      });
      figure.appendChild(steps);
      return figure;
    } catch (error) {
      return null;
    }
  }

  window.FlowChart = { render: render, parse: parse };
})();
