"""DOCX files with SmartArt and drawn text boxes, built from XML in code (our own content)."""

import io

from docx import Document as DocxDocument
from docx.opc.packuri import PackURI
from docx.opc.part import Part
from docx.oxml import parse_xml

NS = (
    'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
    'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships" '
    'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
    'xmlns:dgm="http://schemas.openxmlformats.org/drawingml/2006/diagram" '
    'xmlns:wps="http://schemas.microsoft.com/office/word/2010/wordprocessingShape" '
    'xmlns:mc="http://schemas.openxmlformats.org/markup-compatibility/2006" '
    'xmlns:v="urn:schemas-microsoft-com:vml"'
)
DIAGRAM_DATA = "application/vnd.openxmlformats-officedocument.drawingml.diagramData+xml"
DIAGRAM_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/diagramData"


def smartart_xml(nodes: list[tuple[str, str]], edges: list[tuple[str, str]]) -> bytes:
    """``nodes`` are (model id, text); ``edges`` are (source id, destination id) parOf links."""
    points = (
        '<dgm:pt modelId="doc" type="doc"><dgm:t><a:p><a:r><a:t>root</a:t></a:r></a:p></dgm:t>'
        "</dgm:pt>"
    )
    for model_id, text in nodes:
        points += (
            f'<dgm:pt modelId="{model_id}"><dgm:t><a:bodyPr/><a:p><a:r><a:t>{text}</a:t></a:r>'
            "</a:p></dgm:t></dgm:pt>"
        )
    points += (
        '<dgm:pt modelId="pres1" type="pres"><dgm:t><a:p><a:r><a:t>layout</a:t></a:r></a:p>'
        "</dgm:t></dgm:pt>"
    )
    links = "".join(
        f'<dgm:cxn modelId="c{i}" srcId="{s}" destId="{d}"/>' for i, (s, d) in enumerate(edges)
    )
    links += '<dgm:cxn modelId="cx" type="presOf" srcId="n1" destId="pres1"/>'
    return (
        f"<dgm:dataModel {NS}><dgm:ptLst>{points}</dgm:ptLst><dgm:cxnLst>{links}</dgm:cxnLst>"
        "</dgm:dataModel>"
    ).encode()


def textbox_run(shape_id: int, text: str) -> str:
    return (
        f'<wps:wsp><wps:cNvPr id="{shape_id}" name="s{shape_id}"/><wps:txbx><w:txbxContent>'
        f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:txbxContent></wps:txbx></wps:wsp>"
    )


def connector(start: int, end: int) -> str:
    return (
        f'<wps:wsp><wps:cNvCnPr><a:stCxn id="{start}" idx="0"/><a:endCxn id="{end}" idx="0"/>'
        "</wps:cNvCnPr></wps:wsp>"
    )


def docx_with(
    *,
    smartart: bytes | None = None,
    shapes: str | None = None,
    alternate: str | None = None,
    pict: str | None = None,
) -> bytes:
    """Heading, an intro paragraph, then a paragraph carrying the diagram, then more text."""
    doc = DocxDocument()
    doc.add_heading("Tuberculosis", level=1)
    doc.add_paragraph("Primary infection follows exposure to the bacillus.")
    holder = doc.add_paragraph("Pathway shown below.")
    if smartart is not None:
        part = Part(PackURI("/word/diagrams/data1.xml"), DIAGRAM_DATA, smartart, doc.part.package)
        rid = doc.part.relate_to(part, DIAGRAM_REL)
        holder._p.append(
            parse_xml(
                f'<w:r {NS}><w:drawing><dgm:relIds r:dm="{rid}" r:lo="{rid}" '
                'r:qs="x" r:cs="x"/></w:drawing></w:r>'
            )
        )
    if shapes is not None:
        holder._p.append(parse_xml(f"<w:r {NS}><w:drawing>{shapes}</w:drawing></w:r>"))
    if alternate is not None:
        holder._p.append(parse_xml(f"<w:r {NS}>{alternate}</w:r>"))
    if pict is not None:
        holder._p.append(parse_xml(f"<w:r {NS}><w:pict>{pict}</w:pict></w:r>"))
    doc.add_paragraph("Healing leaves a calcified focus.")
    out = io.BytesIO()
    doc.save(out)
    return out.getvalue()
