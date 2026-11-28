/* Safe Markdown renderer for chat answers (window.SafeMarkdown).

   Everything is built as DOM nodes and filled with textContent / createTextNode: model output is
   NEVER parsed as markup (no HTML-string APIs anywhere, CSP-safe).
   Supported: paragraphs, #/##/### headings, - * + and 1. lists (one nested level), **bold**,
   *italic*, `code`, fenced code blocks, GitHub pipe tables (inside .table-wrap) and the
   ```flowchart fence (drawn by flowchart.js; invalid -> plain preformatted text).

   Text leaves go through options.text(parentNode, string) so the chat page can turn [C#] / [W#]
   markers into chips AFTER escaping. Stored content stays raw Markdown.

   Streaming: render(container, text, options) keeps the blocks it already built (matched by their
   raw text) and replaces only the blocks that changed, so a growing answer does not flicker. The
   last block is always rebuilt; an unclosed code fence is shown as plain text until it closes. */
(function () {
  "use strict";

  var HEADING = /^\s{0,3}(#{1,6})\s+(.*?)\s*#*\s*$/;
  var FENCE_OPEN = /^\s{0,3}```\s*([A-Za-z0-9_-]*)\s*$/;
  var FENCE_CLOSE = /^\s{0,3}```\s*$/;
  var LIST_ITEM = /^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$/;
  var SEPARATOR = /^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$/;
  var INLINE_SOURCE = "`([^`\\n]+)`|\\*\\*([^\\n]+?)\\*\\*|\\*([^*\\s][^*\\n]*?)\\*";

  function el(tag, className) {
    var node = document.createElement(tag);
    if (className) { node.className = className; }
    return node;
  }

  function plainText(parent, text, options) {
    if (options && options.text) { options.text(parent, text); }
    else { parent.appendChild(document.createTextNode(text)); }
  }

  /* ---- inline: `code`, **bold**, *italic* ---- */

  function inline(parent, text, options) {
    var last = 0;
    var match;
    var pattern = new RegExp(INLINE_SOURCE, "g");  // one per call: inline() recurses
    while ((match = pattern.exec(text)) !== null) {
      if (match.index > last) { plainText(parent, text.slice(last, match.index), options); }
      if (match[1] !== undefined) {
        var code = el("code");
        code.textContent = match[1];
        parent.appendChild(code);
      } else if (match[2] !== undefined) {
        var strong = el("strong");
        inline(strong, match[2], options);
        parent.appendChild(strong);
      } else {
        var em = el("em");
        inline(em, match[3], options);
        parent.appendChild(em);
      }
      last = match.index + match[0].length;
    }
    if (last < text.length) { plainText(parent, text.slice(last), options); }
  }

  /* ---- block parsing ---- */

  function isTableRow(line) { return line.indexOf("|") !== -1 && line.trim() !== ""; }

  function splitRow(line) {
    var trimmed = line.trim();
    if (trimmed.charAt(0) === "|") { trimmed = trimmed.slice(1); }
    if (trimmed.charAt(trimmed.length - 1) === "|" && trimmed.charAt(trimmed.length - 2) !== "\\") {
      trimmed = trimmed.slice(0, -1);
    }
    return trimmed.split(/(?<!\\)\|/).map(function (cell) {
      return cell.replace(/\\\|/g, "|").trim();
    });
  }

  function startsBlock(line, next) {
    return FENCE_OPEN.test(line) || HEADING.test(line) || LIST_ITEM.test(line) ||
      (isTableRow(line) && next !== undefined && SEPARATOR.test(next) && next.indexOf("-") !== -1 &&
        next.indexOf("|") !== -1);
  }

  function indentOf(whitespace) { return whitespace.replace(/\t/g, "    ").length; }

  function parseList(lines, start) {
    var i = start;
    var first = LIST_ITEM.exec(lines[i]);
    var base = indentOf(first[1]);
    var ordered = /\d/.test(first[2].charAt(0));
    var startNumber = ordered ? parseInt(first[2], 10) : 1;
    var items = [];
    var raw = [];
    while (i < lines.length) {
      var line = lines[i];
      var m = LIST_ITEM.exec(line);
      if (m) {
        var indent = indentOf(m[1]);
        var isOrdered = /\d/.test(m[2].charAt(0));
        if (indent >= base + 2 && items.length) {
          var parent = items[items.length - 1];
          parent.children = parent.children || { ordered: isOrdered, start: parseInt(m[2], 10) || 1, items: [] };
          parent.children.items.push({ text: m[3] });
        } else if (isOrdered === ordered && indent < base + 2) {
          items.push({ text: m[3], children: null });
        } else {
          break;
        }
        raw.push(line);
        i += 1;
      } else if (line.trim() === "") {
        // a blank line continues the list only when the next non-blank line is an item
        var j = i + 1;
        while (j < lines.length && lines[j].trim() === "") { j += 1; }
        if (j < lines.length && LIST_ITEM.test(lines[j]) &&
            indentOf(LIST_ITEM.exec(lines[j])[1]) >= base && /\d/.test(LIST_ITEM.exec(lines[j])[2].charAt(0)) === ordered) {
          raw.push("");
          i = j;
        } else {
          break;
        }
      } else if (/^\s{2,}\S/.test(line) && items.length && !FENCE_OPEN.test(line)) {
        var target = items[items.length - 1];
        if (target.children && target.children.items.length) {
          var child = target.children.items[target.children.items.length - 1];
          child.text += " " + line.trim();
        } else {
          target.text += " " + line.trim();
        }
        raw.push(line);
        i += 1;
      } else {
        break;
      }
    }
    return {
      block: { type: "list", ordered: ordered, start: startNumber, items: items, raw: raw.join("\n") },
      next: i
    };
  }

  function parseBlocks(text) {
    var lines = String(text).replace(/\r\n?/g, "\n").split("\n");
    var blocks = [];
    var i = 0;
    while (i < lines.length) {
      var line = lines[i];
      if (line.trim() === "") { i += 1; continue; }

      var fence = FENCE_OPEN.exec(line);
      if (fence) {
        var body = [];
        var j = i + 1;
        var closed = false;
        while (j < lines.length) {
          if (FENCE_CLOSE.test(lines[j])) { closed = true; break; }
          body.push(lines[j]);
          j += 1;
        }
        blocks.push({
          type: "fence", lang: fence[1].toLowerCase(), lines: body, closed: closed,
          raw: lines.slice(i, closed ? j + 1 : j).join("\n")
        });
        i = closed ? j + 1 : j;
        continue;
      }

      var heading = HEADING.exec(line);
      if (heading) {
        blocks.push({ type: "heading", level: heading[1].length, text: heading[2], raw: line });
        i += 1;
        continue;
      }

      if (isTableRow(line) && i + 1 < lines.length && lines[i + 1].indexOf("-") !== -1 &&
          lines[i + 1].indexOf("|") !== -1 && SEPARATOR.test(lines[i + 1])) {
        var rows = [];
        var k = i + 2;
        while (k < lines.length && isTableRow(lines[k]) && !FENCE_OPEN.test(lines[k])) {
          rows.push(splitRow(lines[k]));
          k += 1;
        }
        blocks.push({
          type: "table", head: splitRow(line), rows: rows, raw: lines.slice(i, k).join("\n")
        });
        i = k;
        continue;
      }

      if (LIST_ITEM.test(line)) {
        var parsed = parseList(lines, i);
        blocks.push(parsed.block);
        i = parsed.next;
        continue;
      }

      var paragraph = [line];
      var p = i + 1;
      while (p < lines.length && lines[p].trim() !== "" && !startsBlock(lines[p], lines[p + 1])) {
        paragraph.push(lines[p]);
        p += 1;
      }
      blocks.push({ type: "paragraph", text: paragraph.join("\n"), raw: paragraph.join("\n") });
      i = p;
    }
    return blocks;
  }

  /* ---- building DOM nodes ---- */

  function preformatted(lines, className) {
    var pre = el("pre", className || "md-code");
    var code = el("code");
    code.textContent = lines.join("\n");
    pre.appendChild(code);
    return pre;
  }

  function buildList(block, options) {
    var list = el(block.ordered ? "ol" : "ul");
    if (block.ordered && block.start && block.start !== 1) { list.setAttribute("start", String(block.start)); }
    block.items.forEach(function (item) {
      var li = el("li");
      inline(li, item.text, options);
      if (item.children) {
        var sub = el(item.children.ordered ? "ol" : "ul");
        item.children.items.forEach(function (child) {
          var subItem = el("li");
          inline(subItem, child.text, options);
          sub.appendChild(subItem);
        });
        li.appendChild(sub);
      }
      list.appendChild(li);
    });
    return list;
  }

  function buildTable(block, options) {
    var wrap = el("div", "table-wrap");
    var table = el("table");
    var columns = block.head.length;
    var thead = el("thead");
    var headRow = el("tr");
    block.head.forEach(function (cell) {
      var th = el("th");
      th.setAttribute("scope", "col");
      inline(th, cell, options);
      headRow.appendChild(th);
    });
    thead.appendChild(headRow);
    table.appendChild(thead);
    var tbody = el("tbody");
    block.rows.forEach(function (cells) {
      var tr = el("tr");
      for (var c = 0; c < columns; c += 1) {
        var td = el("td");
        inline(td, cells[c] || "", options);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    });
    table.appendChild(tbody);
    wrap.appendChild(table);
    return wrap;
  }

  function buildBlock(block, options, isLast) {
    if (block.type === "heading") {
      var h = el("h" + Math.min(6, block.level + 2), "md-heading");
      inline(h, block.text, options);
      return h;
    }
    if (block.type === "list") { return buildList(block, options); }
    if (block.type === "table") { return buildTable(block, options); }
    if (block.type === "fence") {
      if (block.lang === "flowchart" && block.closed && window.FlowChart) {
        var chart = window.FlowChart.render(block.lines.join("\n"));
        if (chart) { return chart; }
      }
      return preformatted(block.lines, "md-code");
    }
    var p = el("p");
    inline(p, block.text, options);
    return p;
  }

  /* ---- public: render with block reuse ---- */

  function render(container, text, options) {
    options = options || {};
    var state = container.__mdState;
    var signature = options.signature || "";
    if (!state || state.signature !== signature) {
      state = { signature: signature, blocks: [] };
      container.__mdState = state;
    }
    var blocks = parseBlocks(text);
    var next = [];
    blocks.forEach(function (block, index) {
      var isLast = index === blocks.length - 1;
      var previous = state.blocks[index];
      if (!isLast && previous && previous.raw === block.raw && previous.type === block.type &&
          previous.closed === block.closed) {
        next.push(previous);
        return;
      }
      block.node = buildBlock(block, options, isLast);
      next.push(block);
    });
    state.blocks = next;
    next.forEach(function (block, index) {
      var existing = container.childNodes[index];
      if (existing === block.node) { return; }
      if (existing) { container.replaceChild(block.node, existing); }
      else { container.appendChild(block.node); }
    });
    while (container.childNodes.length > next.length) { container.removeChild(container.lastChild); }
    container.classList.add("message-md");
  }

  window.SafeMarkdown = { render: render, parseBlocks: parseBlocks };
})();
