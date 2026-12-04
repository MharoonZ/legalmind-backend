"""Decimal chapter numbers and cited divisions, as printed in a consolidated labour code.

A line-wrapped cross-reference ("...constituted under" / "Chapter 6.2 of the
Code;") starts a line exactly as a chapter heading does. Read as a heading it
closes the section in progress, and every later clause of that section loses
its parent and cannot be chunked.
"""
from tests.test_legal_structure_generic_regressions import document, exact, unique

from app.services.legal_chunking import ROOT_KINDS
from app.services.legal_structure import parse_structure


def rooted(parsed, node) -> bool:
    nodes = {n.id: n for n in parsed.nodes}
    while node is not None:
        if node.kind in ROOT_KINDS:
            return True
        node = nodes.get(node.parent_id)
    return False


def kinds(parsed, kind):
    return [(n.label, n.heading) for n in parsed.nodes if n.kind == kind]


def test_a_decimal_chapter_number_is_one_label():
    source = document(
        (90, "PART I\nOPERATION AND DEFINITIONS\n"),
        (130, "CHAPTER 1.1\nTITLE, EXTENT AND COMMENCEMENT\n"),
        (170, "1. Short title.- This Code may be called the Example Labour Code.\n"),
        (210, "CHAPTER 1.2\nKEY DEFINITIONS\n"),
        (250, "2. Definitions.- In this Code, worker means a person employed for hire.\n"),
        (290, "CHAPTER 5.4.\nGROUP INCENTIVE SCHEME\n"),
        (330, "3. Scheme.- Every employer shall introduce a group incentive scheme.\n"),
    )
    parsed = parse_structure([source])
    assert [label for label, _ in kinds(parsed, "chapter")] == ["1.1", "1.2", "5.4"]
    assert unique(parsed, "section", "3").parent_id == unique(parsed, "chapter", "5.4").id
    exact(parsed, source)


def test_a_cited_chapter_does_not_end_the_section():
    source = document(
        (90, "CHAPTER 1.3\nOTHER DEFINITIONS\n"),
        (130, "5. Definitions.- (1) In this Code:\n"),
        (170, "(zz) “Tribunal” means a Labour Appellate Tribunal constituted under\n"),
        (210, "Chapter 6.2 of the Code;\n"),
        (250, "(aaa) “unlawful lock-out” means a lock-out which is unlawful under the Code; and\n"),
        (290, "(bbb) “unlawful strike” means a strike which is unlawful under the Code.\n"),
        (330, "6. Sealing.- If it appears to an Inspector that:\n"),
        (370, "(a) any person is found to be engaged in bonded labour in contravention of\n"),
        (410, "Chapter 2.2 of the Code; and\n"),
        (450, "(b) a child has been engaged on work in contravention of\n"),
        (490, "Chapter 2.5.\n"),
        (530, "7. Duties.- Every worker shall take reasonable care.\n"),
    )
    parsed = parse_structure([source])
    assert [label for label, _ in kinds(parsed, "chapter")] == ["1.3"]
    for label in ("zz", "aaa", "bbb"):
        assert rooted(parsed, unique(parsed, "paragraph", label)), label
    assert "Chapter 6.2 of the Code;" in unique(parsed, "paragraph", "zz").own_text
    assert all(rooted(parsed, n) for n in parsed.nodes if n.kind in {"paragraph", "subsection"})
    assert "Chapter 2.5." in next(n.own_text for n in parsed.nodes if n.kind == "paragraph" and n.label == "b")
    assert sum(w["code"] == "division_reference_not_heading" for w in parsed.warnings) == 3
    exact(parsed, source)


def test_a_list_of_cited_parts_and_chapters_stays_in_its_subsection():
    source = document(
        (90, "433. Exemptions.- (1) The Government may exempt an establishment.\n"),
        (130, "(3) No exemption shall be granted with respect to:\n"),
        (170, "(a) \n"),
        (190, "Part I;\n"),
        (210, "(b) \n"),
        (230, "Part III except those areas as specified in sub-section (2) above;\n"),
        (250, "(c) \n"),
        (270, "Part IV other than section 247;\n"),
        (290, "(d) \n"),
        (310, "Chapter 5.6;\n"),
        (330, "(e) \n"),
        (350, "Part VI; and\n"),
        (370, "(f) \n"),
        (390, "Part VII.\n"),
        (430, "434. Repeal.- The enactments in the Schedule are repealed.\n"),
    )
    parsed = parse_structure([source])
    assert kinds(parsed, "part") == [] and kinds(parsed, "chapter") == []
    letters = [n for n in parsed.nodes if n.kind == "paragraph"]
    assert [n.label for n in letters] == ["a", "b", "c", "d", "e", "f"]
    assert all(rooted(parsed, n) for n in letters)
    assert "Part VII." in letters[-1].own_text
    exact(parsed, source)


def test_real_headings_are_still_headings():
    source = document(
        (90, "1. Short title.- This Act may be called the Example Act.\n"),
        (130, "PART II\nFUNDAMENTAL PRINCIPLES\n"),
        (170, "Chapter I\nPreliminary\n"),
        (210, "2. Application.- This Act applies to every establishment.\n"),
        (250, "CHAPTER 6.1 - DISPUTE RESOLUTION BODIES\n"),
        (290, "3. Mediators.- The Government shall appoint mediators.\n"),
    )
    parsed = parse_structure([source])
    assert [label for label, _ in kinds(parsed, "part")] == ["II"]
    assert [label for label, _ in kinds(parsed, "chapter")] == ["I", "6.1"]
    exact(parsed, source)
