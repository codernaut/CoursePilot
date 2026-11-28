"""Text of Word diagrams that cannot be extracted as pictures: SmartArt
(``word/diagrams/data*.xml``) and drawn shapes / text boxes (``w:txbxContent``).

The result is one outline per diagram ("Diagram: A → B; B → C / D") so the AI can redraw it as a
flowchart. SmartArt gives nodes and ``parOf`` connections; drawn shapes give their text and, when
the connector ids resolve (``a:stCxn`` / ``a:endCxn``), the arrows, otherwise the shapes are listed
in document order. ``mc:AlternateContent`` is read once (``mc:Choice``; the ``mc:Fallback`` copy is
skipped). python-docx never returns text-box paragraphs as body text, so nothing is duplicated.
A damaged diagram is skipped; it never fails the document.
"""

from typing import Any

from lxml import etree

MAX_NODES = 200
MAX_DIAGRAM_CHARS = 4000
MAX_NODE_CHARS = 200
MAX_DIAGRAM_PART_BYTES = 2 * 1024 * 1024

_W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_A = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_DGM = "http://schemas.openxmlformats.org/drawingml/2006/diagram"
_WPS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
_MC = "http://schemas.openxmlformats.org/markup-compatibility/2006"

ARROW = " → "


def _q(ns: str, tag: str) -> str:
    return f"{{{ns}}}{tag}"


def _in_fallback(element: Any) -> bool:
    parent = element.getparent()
    while parent is not None:
        if parent.tag == _q(_MC, "Fallback"):
            return True
        parent = parent.getparent()
    return False


def _has_ancestor(element: Any, tag: str, stop: Any = None) -> bool:
    parent = element.getparent()
    while parent is not None and parent is not stop:
        if parent.tag == tag:
            return True
        parent = parent.getparent()
    return False


def _clean(text: str) -> str:
    return " ".join(text.split())[:MAX_NODE_CHARS]


def outline(nodes: list[str], edges: list[tuple[int, int]], *, label: str = "Diagram") -> str:
    """ "Diagram: A → B / C; D → E; F" (fan-out joined with " / ", unconnected nodes by name)."""
    targets: dict[int, list[int]] = {}
    for src, dest in edges:
        if src != dest and dest not in targets.setdefault(src, []):
            targets[src].append(dest)
    parts: list[str] = []
    connected: set[int] = set()
    for src, dests in targets.items():
        connected.add(src)
        connected.update(dests)
        parts.append(nodes[src] + ARROW + " / ".join(nodes[d] for d in dests))
    parts.extend(name for index, name in enumerate(nodes) if index not in connected)
    return f"{label}: " + "; ".join(parts)[:MAX_DIAGRAM_CHARS]


def smartart_outline(blob: bytes) -> str | None:
    """The outline of one SmartArt data part, or ``None`` when it has no text or is damaged."""
    if len(blob) > MAX_DIAGRAM_PART_BYTES:
        return None
    try:
        parser = etree.XMLParser(
            resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False
        )
        root = etree.fromstring(blob, parser)
    except Exception:
        return None
    ids: dict[str, int] = {}
    nodes: list[str] = []
    for point in root.iter(_q(_DGM, "pt")):
        if point.get("type", "node") != "node" or len(nodes) >= MAX_NODES:
            continue
        text = _clean(" ".join(t.text or "" for t in point.iter(_q(_A, "t"))))
        model_id = point.get("modelId")
        if text and model_id:
            ids[model_id] = len(nodes)
            nodes.append(text)
    if not nodes:
        return None
    edges: list[tuple[int, int]] = []
    for connection in root.iter(_q(_DGM, "cxn")):
        if connection.get("type", "parOf") != "parOf":
            continue
        src, dest = ids.get(connection.get("srcId", "")), ids.get(connection.get("destId", ""))
        if src is not None and dest is not None:
            edges.append((src, dest))
    return outline(nodes, edges)


def _box_text(box: Any) -> str:
    paragraphs = []
    for paragraph in box.iter(_q(_W, "p")):
        text = "".join(t.text or "" for t in paragraph.iter(_q(_W, "t")))
        if text.strip():
            paragraphs.append(text)
    return _clean(" ".join(paragraphs))


def shapes_outline(element: Any) -> str | None:
    """The outline of the drawn shapes / text boxes inside one paragraph or table, if any."""
    boxes = [
        box
        for box in element.iter(_q(_W, "txbxContent"))
        if not _in_fallback(box) and not _has_ancestor(box, _q(_W, "txbxContent"))
    ]
    nodes: list[str] = []
    ids: dict[str, int] = {}
    seen: set[int] = set()
    for shape in element.iter(_q(_WPS, "wsp")):
        if _in_fallback(shape):
            continue
        box = next(iter(shape.iter(_q(_W, "txbxContent"))), None)
        if box is None:
            continue
        seen.add(id(box))
        text = _box_text(box)
        if not text or len(nodes) >= MAX_NODES:
            continue
        shape_id = next((p.get("id") for p in shape.iter(_q(_WPS, "cNvPr"))), None)
        if shape_id:
            ids[shape_id] = len(nodes)
        nodes.append(text)
    for box in boxes:  # text boxes that are not wps shapes (legacy VML)
        if id(box) in seen:
            continue
        text = _box_text(box)
        if text and len(nodes) < MAX_NODES:
            nodes.append(text)
    if not nodes:
        return None
    edges: list[tuple[int, int]] = []
    for connector in element.iter(_q(_WPS, "cNvCnPr")):
        if _in_fallback(connector):
            continue
        start = next(iter(connector.iter(_q(_A, "stCxn"))), None)
        end = next(iter(connector.iter(_q(_A, "endCxn"))), None)
        if start is None or end is None:
            continue
        src, dest = ids.get(start.get("id", "")), ids.get(end.get("id", ""))
        if src is not None and dest is not None:
            edges.append((src, dest))
    label = "Diagram" if len(nodes) > 1 or edges else "Text box"
    return outline(nodes, edges, label=label)


def diagram_texts(document: Any, element: Any) -> list[str]:
    """Outlines for every SmartArt diagram and for the shape group of ``element``, in order."""
    found: list[str] = []
    try:
        for rel in element.iter(_q(_DGM, "relIds")):
            if _in_fallback(rel):
                continue
            part = document.part.related_parts.get(str(rel.get(_q(_R, "dm"))))
            blob = getattr(part, "blob", None)
            text = smartart_outline(blob) if isinstance(blob, bytes) else None
            if text:
                found.append(text)
        shapes = shapes_outline(element)
        if shapes:
            found.append(shapes)
    except Exception:  # noqa: S110 - a damaged diagram only loses that diagram
        pass
    return found
