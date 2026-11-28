"""DOCX diagram text: SmartArt, drawn shapes with and without connectors, AlternateContent read
once, text never duplicated or dropped, damaged diagrams skipped."""

from app.ingestion.parsers import ParseLimits, parse_document
from tests.diagram_docs import connector, docx_with, smartart_xml, textbox_run

ARROW = "→"


def texts(data: bytes) -> list[str]:
    return [s.text for s in parse_document("docx", data, ParseLimits()).sections]


def diagram_sections(data: bytes) -> list[str]:
    return [t for t in texts(data) if t.startswith(("Diagram:", "Text box:"))]


def test_smartart_nodes_and_connections() -> None:
    xml = smartart_xml(
        [("n1", "Exposure"), ("n2", "Primary infection"), ("n3", "Healed"), ("n4", "Progressive")],
        [("n1", "n2"), ("n2", "n3"), ("n2", "n4")],
    )
    data = docx_with(smartart=xml)
    assert diagram_sections(data) == [
        f"Diagram: Exposure {ARROW} Primary infection; "
        f"Primary infection {ARROW} Healed / Progressive"
    ]
    parsed = parse_document("docx", data, ParseLimits())
    section = next(s for s in parsed.sections if s.text.startswith("Diagram:"))
    assert section.heading_path == ("Tuberculosis",) and section.kind == "body"
    # document order: intro, pathway paragraph, the diagram, the rest
    assert parsed.sections[0].text.startswith("Primary infection")
    assert "layout" not in section.text and "root" not in section.text  # not real nodes


def test_smartart_unconnected_nodes_are_listed() -> None:
    data = docx_with(smartart=smartart_xml([("n1", "Alpha"), ("n2", "Beta")], []))
    assert diagram_sections(data) == ["Diagram: Alpha; Beta"]


def test_malformed_smartart_is_skipped_without_failing() -> None:
    data = docx_with(smartart=b"<dgm:dataModel><broken")
    parsed = parse_document("docx", data, ParseLimits())
    assert diagram_sections(data) == []
    assert any("Healing leaves" in s.text for s in parsed.sections)


def test_text_boxes_with_connectors() -> None:
    shapes = textbox_run(11, "Start") + textbox_run(12, "Decide") + textbox_run(13, "Stop")
    shapes += connector(11, 12) + connector(12, 13)
    assert diagram_sections(docx_with(shapes=shapes)) == [
        f"Diagram: Start {ARROW} Decide; Decide {ARROW} Stop"
    ]


def test_text_boxes_without_resolvable_connectors_are_listed_in_order() -> None:
    shapes = textbox_run(1, "First") + textbox_run(2, "Second") + connector(98, 99)
    assert diagram_sections(docx_with(shapes=shapes)) == ["Diagram: First; Second"]


def test_a_single_text_box_is_labelled_as_a_text_box() -> None:
    assert diagram_sections(docx_with(shapes=textbox_run(5, "Remember this"))) == [
        "Text box: Remember this"
    ]


def test_alternate_content_is_not_counted_twice() -> None:
    alternate = (
        "<mc:AlternateContent><mc:Choice><w:drawing>"
        + textbox_run(1, "Choice text")
        + "</w:drawing></mc:Choice><mc:Fallback><w:pict><v:shape><v:textbox>"
        "<w:txbxContent><w:p><w:r><w:t>Choice text</w:t></w:r></w:p></w:txbxContent>"
        "</v:textbox></v:shape></w:pict></mc:Fallback></mc:AlternateContent>"
    )
    data = docx_with(alternate=alternate)
    assert diagram_sections(data) == ["Text box: Choice text"]
    assert sum(t.count("Choice text") for t in texts(data)) == 1


def test_legacy_vml_text_boxes_are_read() -> None:
    pict = (
        "<v:shape><v:textbox><w:txbxContent><w:p><w:r><w:t>Old box</w:t></w:r></w:p>"
        "</w:txbxContent></v:textbox></v:shape>"
    )
    assert diagram_sections(docx_with(pict=pict)) == ["Text box: Old box"]


def test_no_text_is_dropped_or_duplicated() -> None:
    shapes = textbox_run(1, "Inside box")
    data = docx_with(shapes=shapes)
    body = texts(data)
    assert any("Primary infection follows" in t for t in body)
    assert any("Pathway shown below." in t for t in body)
    assert any("Healing leaves" in t for t in body)
    assert sum(t.count("Inside box") for t in body) == 1  # once, as the diagram section


def test_node_count_is_capped() -> None:
    many = [(f"n{i}", f"Step {i}") for i in range(500)]
    data = docx_with(smartart=smartart_xml(many, []))
    (section,) = diagram_sections(data)
    assert section.count("Step ") == 200
