"""Exercise the file boundary with real packages, including unreferenced parts."""
from io import BytesIO
from zipfile import ZipFile

import docx
import openpyxl
import pptx
import pytest
from PIL import Image, PngImagePlugin

from docker.pii_documents.contracts import Policy, Reject
from docker.pii_documents.office import read


NAME = "Анна Петрова"
REPLACEMENT = "Ирина Белова"
PRIVATE = "private@example.org"
FORMATS = ["docx", "xlsx", "pptx"]


def rebuild(path, **settings):
    parsed = read(path, path.suffix[1:], Policy(**settings))
    result = path.with_stem("result")
    values = [s.replace(NAME, REPLACEMENT).replace(PRIVATE, "<EMAIL_1>") for s in parsed.texts]
    parsed.write(values, result)
    with ZipFile(result) as output:
        for name in output.namelist():
            assert NAME.encode() not in output.read(name), name
            assert PRIVATE.encode() not in output.read(name), name
            assert b"private-image-comment" not in output.read(name), name
    return parsed, result


def make_file(tmp_path, ext, *, image=False):
    path = tmp_path / ("sample." + ext)
    picture = BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("Description", "private-image-comment")
    Image.new("RGB", (20, 15), "purple").save(picture, format="PNG", pnginfo=metadata)
    picture.seek(0)
    if ext == "docx":
        doc = docx.Document()
        doc.add_paragraph(NAME)
        if image:
            doc.add_picture(picture)
    elif ext == "xlsx":
        from openpyxl.drawing.image import Image as XLImage
        doc = openpyxl.Workbook()
        doc.active["A1"] = NAME
        if image:
            doc.active.add_image(XLImage(picture), "C1")
    elif ext == "pptx":
        doc = pptx.Presentation()
        slide = doc.slides.add_slide(doc.slide_layouts[6])
        slide.shapes.add_textbox(0, 0, 1000000, 500000).text = NAME
        if image:
            slide.shapes.add_picture(picture, 0, 500000)
    else:
        raise AssertionError(ext)
    doc.save(path)
    return path


def amend(path, part, transform):
    # Repack the fixture instead of writing duplicate ZIP entries.
    with ZipFile(path) as src:
        items = {name: src.read(name) for name in src.namelist()}
    items[part] = transform(items[part])
    with ZipFile(path, "w") as dst:
        for name, value in items.items():
            dst.writestr(name, value)


@pytest.mark.parametrize("ext", FORMATS)
def test_unknown_parts_rejected_unless_explicitly_removed(tmp_path, ext):
    path = make_file(tmp_path, ext)
    with ZipFile(path, "a") as package:
        package.writestr("unexpected.xml", f"<value>{PRIVATE}</value>")
    with pytest.raises(Reject):
        read(path, ext, Policy())
    parsed, result = rebuild(path, unsupported_content="strip")
    assert parsed.removed
    assert REPLACEMENT in read(result, ext, Policy()).texts


@pytest.mark.parametrize("ext", FORMATS)
def test_images_never_bypass_policy_or_retain_metadata(tmp_path, ext):
    path = make_file(tmp_path, ext, image=True)
    with pytest.raises(Reject):
        read(path, ext, Policy())
    for action in ("allow", "strip"):
        parsed, result = rebuild(path, images=action)
        assert parsed.images == 1
        with ZipFile(result) as z:
            media = [z.read(n) for n in z.namelist() if "/media/" in n]
            assert len(media) == int(action == "allow")
            if media:
                assert Image.open(BytesIO(media[0])).size == (20, 15)
        assert REPLACEMENT in read(result, ext, Policy(images=action)).texts


@pytest.mark.parametrize("ext", FORMATS)
def test_never_allow_embedded_objects(tmp_path, ext):
    path = make_file(tmp_path, ext)
    with ZipFile(path, "a") as package:
        package.writestr("word/embeddings/file.bin", b"private")
    with pytest.raises(Reject):
        read(path, ext, Policy(images="allow", unsupported_content="strip"))


@pytest.mark.parametrize("ext", FORMATS)
def test_contents_must_match_format_and_budgets(tmp_path, ext):
    path = make_file(tmp_path, ext)
    with pytest.raises(Reject):
        read(path, "docx" if ext != "docx" else "xlsx", Policy())
    for limits in ({"max_chars": 2}, {"max_expanded_bytes": 1000}, {"max_elements": 1}):
        with pytest.raises(Reject) as err:
            read(path, ext, Policy(**limits))
        assert err.value.status == 413


def test_docx_runs_headers_and_nested_tables(tmp_path):
    path = tmp_path / "input.docx"
    doc = docx.Document()
    doc.core_properties.author = PRIVATE
    doc.sections[0].header.paragraphs[0].text = PRIVATE
    doc.sections[0].footer.paragraphs[0].text = "page"
    p = doc.add_paragraph()
    p.add_run("Анна Пет").bold = True
    p.add_run("рова")
    p.add_run(PRIVATE).font.hidden = True
    doc.add_table(1, 1).cell(0, 0).add_table(1, 1).cell(0, 0).text = PRIVATE
    doc.save(path)

    parsed, result = rebuild(path)
    assert parsed.texts.count(PRIVATE) == 2
    assert NAME in parsed.texts
    output = docx.Document(result)
    assert output.paragraphs[0].text == REPLACEMENT
    assert output.paragraphs[0].runs[0].bold
    assert output.sections[0].header.paragraphs[0].text == "<EMAIL_1>"
    assert output.sections[0].footer.paragraphs[0].text == "page"
    assert output.tables[0].cell(0, 0).tables[0].cell(0, 0).text == "<EMAIL_1>"


def test_docx_unknown_element_in_known_part(tmp_path):
    path = make_file(tmp_path, "docx")
    amend(path, "word/document.xml", lambda raw: raw.replace(
        b"<w:body>", b"<w:body><w:unknown>private@example.org</w:unknown>"))
    with pytest.raises(Reject):
        read(path, "docx", Policy())
    parsed, _ = rebuild(path, unsupported_content="strip")
    assert parsed.removed


def test_xlsx_hidden_data_and_static_values(tmp_path):
    path = tmp_path / "input.xlsx"
    book = openpyxl.Workbook()
    sheet = book.active
    sheet.title = NAME
    sheet["B1"] = PRIVATE
    sheet["B1"].font = openpyxl.styles.Font(bold=True)
    sheet["C3"] = 123.25
    sheet["D4"] = PRIVATE
    sheet.row_dimensions[4].hidden = True
    sheet["F1"] = PRIVATE
    sheet.column_dimensions["F"].hidden = True
    sheet.merge_cells("B1:C1")
    sheet["A1"].comment = openpyxl.comments.Comment(PRIVATE, PRIVATE)
    hidden = book.create_sheet("Hidden")
    hidden.sheet_state = "hidden"
    hidden["A1"] = PRIVATE
    book.save(path)
    parsed, result = rebuild(path)
    assert parsed.texts.count(PRIVATE) == 1
    assert "123.25" in parsed.texts
    output = openpyxl.load_workbook(result)
    assert output.sheetnames == [REPLACEMENT]
    assert output.active["B1"].value == "<EMAIL_1>"
    assert output.active["B1"].font.bold
    assert output.active["C3"].value == 123.25
    assert "B1:C1" in output.active.merged_cells


def test_xlsx_formula_requires_cache_and_is_rebuilt_as_literal(tmp_path):
    path = tmp_path / "input.xlsx"
    book = openpyxl.Workbook()
    book.active["A1"] = '=CONCAT("private@example.org","!")'
    book.active["B1"] = "=value"
    book.active["B1"].data_type = "s"
    book.save(path)
    with pytest.raises(Reject):
        read(path, "xlsx", Policy())
    amend(path, "xl/worksheets/sheet1.xml", lambda raw: raw.replace(b"<v></v>", b"<v>123</v>"))
    parsed, result = rebuild(path)
    assert "123" in parsed.texts
    output = openpyxl.load_workbook(result).active
    assert output["A1"].value == 123
    assert output["B1"].value == "=value"
    assert output["B1"].data_type == "s"


def test_pptx_groups_notes_and_hidden_slides(tmp_path):
    path = tmp_path / "input.pptx"
    deck = pptx.Presentation()
    slide = deck.slides.add_slide(deck.slide_layouts[6])
    group = slide.shapes.add_group_shape()
    group.shapes.add_textbox(0, 0, 1000000, 500000).text = NAME
    slide.shapes.add_table(1, 1, 0, 500000, 1000000, 500000).table.cell(0, 0).text = PRIVATE
    slide.notes_slide.notes_text_frame.text = "Call " + NAME
    hidden = deck.slides.add_slide(deck.slide_layouts[6])
    hidden._element.set("show", "0")
    hidden.shapes.add_textbox(0, 0, 1000000, 500000).text = PRIVATE
    deck.save(path)
    parsed, result = rebuild(path)
    assert parsed.texts.count(PRIVATE) == 1
    output = pptx.Presentation(result)
    assert len(output.slides) == 1
    slide = output.slides[0]
    assert slide.shapes[0].text == REPLACEMENT
    assert slide.shapes[1].table.cell(0, 0).text == "<EMAIL_1>"
    assert slide.notes_slide.notes_text_frame.text == "Call " + REPLACEMENT


@pytest.mark.parametrize(("ext", "part", "end"), [
    ("pptx", "ppt/slides/slide1.xml", b"</p:cSld>"),
    ("xlsx", "xl/worksheets/sheet1.xml", b"</row>"),
])
def test_unknown_nested_content_obeys_policy(tmp_path, ext, part, end):
    source = make_file(tmp_path, ext)
    amend(source, part, lambda data: data.replace(end, b"<extra>private@example.org</extra>" + end))
    with pytest.raises(Reject):
        read(source, ext, Policy())
    parsed, _ = rebuild(source, unsupported_content="strip")
    assert parsed.removed


@pytest.mark.parametrize("ext", FORMATS)
def test_reading_a_large_or_corrupt_office_file_fails_without_exposing_text(tmp_path, ext):
    source = make_file(tmp_path, ext)
    with pytest.raises(Reject) as err:
        read(source, ext, Policy(max_bytes=50))
    assert err.value.status == 413
    with ZipFile(source, "a") as z:
        z.writestr("word/vbaProject.bin", b"private-data")
    with pytest.raises(Reject):
        read(source, ext, Policy(unsupported_content="strip"))


def test_shared_strings_are_per_cell_and_unused_values_disappear(tmp_path):
    source = make_file(tmp_path, "xlsx")
    amend(source, "xl/worksheets/sheet1.xml", lambda data: data[:data.index(b"<sheetData>")] +
          b'<sheetData><row r="1"><c r="A1" t="s"><v>0</v></c><c r="B1" t="s"><v>0</v></c></row>' +
          data[data.index(b"</sheetData>"):])
    with ZipFile(source, "a") as z:
        z.writestr("xl/sharedStrings.xml",
                   '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
                   '<si><r><t>Анна Пет</t></r><r><t>рова</t></r></si>'
                   '<si><t>private@example.org</t></si></sst>')
    parsed, result = rebuild(source)
    assert parsed.texts.count(NAME) == 2
    assert list(openpyxl.load_workbook(result).active.values) == [(REPLACEMENT, REPLACEMENT)]


def test_docx_inline_data_is_not_ordinary_text(tmp_path):
    source = tmp_path / "input.docx"
    doc = docx.Document()
    doc.add_paragraph("data:image/png;base64,ABCD")
    doc.save(source)
    with pytest.raises(Reject):
        read(source, "docx", Policy())


def test_word_header_text_survives_without_moving_an_orphan_into_view(tmp_path):
    source = make_file(tmp_path, "docx")
    with ZipFile(source, "a") as z:
        z.writestr("word/header77.xml", '<w:hdr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
                   '<w:p><w:r><w:t>private@example.org</w:t></w:r></w:p></w:hdr>')
    parsed, result = rebuild(source)
    assert PRIVATE not in parsed.texts
    assert not docx.Document(result).sections[0].header.paragraphs[0].text


def test_xlsx_table_values_survive_without_the_original_column_labels(tmp_path):
    source = tmp_path / "input.xlsx"
    book = openpyxl.Workbook()
    book.active.append([PRIVATE, "Total"])
    book.active.append([NAME, 123])
    book.active.add_table(openpyxl.worksheet.table.Table(displayName="Contacts", ref="A1:B2"))
    book.save(source)
    parsed, result = rebuild(source)
    assert parsed.removed
    assert list(openpyxl.load_workbook(result).active.values) == [("<EMAIL_1>", "Total"), (REPLACEMENT, 123)]


def test_xlsx_totals_merge_cost_across_sheets(tmp_path):
    source = tmp_path / "input.xlsx"
    book = openpyxl.Workbook()
    for sheet in [book.active, book.create_sheet()]:
        sheet.merge_cells("A1:T50")
    book.save(source)
    with pytest.raises(Reject) as err:
        read(source, "xlsx", Policy(max_elements=1500))
    assert err.value.status == 413


def test_presentation_placeholder_line_breaks_do_not_join_unrelated_words(tmp_path):
    source = tmp_path / "input.pptx"
    deck = pptx.Presentation()
    for layout in [0, 1, 2]:
        slide = deck.slides.add_slide(deck.slide_layouts[layout])
        slide.shapes.title.text = "Contacts\v" + NAME
    deck.save(source)
    parsed, result = rebuild(source)
    assert parsed.texts == ["Contacts\n" + NAME] * 3
    assert [s.shapes[0].text for s in pptx.Presentation(result).slides] == ["Contacts\n" + REPLACEMENT] * 3


def test_office_strip_does_not_inflate_removed_media(tmp_path, monkeypatch):
    source = make_file(tmp_path, "docx", image=True)
    original = ZipFile.read

    def checked(archive, member, *args, **kwargs):
        assert "/media/" not in getattr(member, "filename", member)
        return original(archive, member, *args, **kwargs)

    monkeypatch.setattr(ZipFile, "read", checked)
    assert read(source, "docx", Policy(images="strip")).images == 1
