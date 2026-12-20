"""Reopen regenerated PDFs and inspect both text and non-text objects."""
import pytest
from PIL import Image
from pypdf import PdfReader, PdfWriter
from pypdf.actions import JavaScript
from pypdf.annotations import Rectangle
from pypdf.generic import DecodedStreamObject, NameObject
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

from docker.pii_documents import pdf
from docker.pii_documents.contracts import Policy, Reject


def make_pdf(tmp_path, *, text=True, image=None, second_page=False):
    source = tmp_path / "input.pdf"
    canvas = Canvas(str(source), pagesize=(300, 450))
    canvas.setAuthor("private@example.org")
    if text:
        canvas.drawString(20, 400, "Contact")
        canvas.drawString(20, 360, "a@example.org")
    if second_page:
        canvas.showPage()
        canvas.setPageSize((600, 800))
        canvas.drawString(20, 400, "Second page")
    if image:
        img = Image.new("RGB", (20, 30), "red")
        if image == "inline":
            canvas.drawInlineImage(img, 30, 60, 120, 180)
        else:
            canvas.drawImage(ImageReader(img), 30, 60, 120, 180)
    canvas.save()
    return source


def test_rebuild_uses_only_replacement_text_and_clean_metadata(tmp_path):
    source = make_pdf(tmp_path, second_page=True)
    doc = pdf.read(source, "pdf", Policy())
    assert "a@example.org" in "\n".join(doc.texts)
    output = tmp_path / "sanitized.pdf"
    doc.rebuild([s.replace("a@example.org", "Иван Сергеевич <EMAIL_1>") for s in doc.texts], output)
    reader = PdfReader(output, strict=True)
    assert len(reader.pages) == 2
    assert reader.pages[1].mediabox.width == 600
    assert reader.pages[0].extract_text().splitlines() == ["Contact", "Иван Сергеевич <EMAIL_1>"]
    assert reader.pages[1].extract_text().strip() == "Second page"
    assert "private@example.org" not in str(reader.metadata)
    assert not reader.attachments
    # A second pass should also accept the newly generated PDF.
    assert "Иван Сергеевич" in "\n".join(pdf.read(output, "pdf", Policy()).texts)


@pytest.mark.parametrize("kind", ["xobject", "inline"])
def test_image_on_final_page_can_block_or_be_removed_or_explicitly_allowed(tmp_path, kind):
    source = make_pdf(tmp_path, second_page=True, image=kind)
    with pytest.raises(Reject):
        pdf.read(source, "pdf", Policy())
    output = tmp_path / "result.pdf"
    for action, count in (("allow", 1), ("strip", 0)):
        doc = pdf.read(source, "pdf", Policy(images=action))
        assert doc.images == 1
        doc.rebuild([s.replace("a@example.org", "<EMAIL_1>") for s in doc.texts], output)
        pages = PdfReader(output).pages
        assert len(pages[1].images) == count
        assert "<EMAIL_1>" in pages[0].extract_text()
        if count:
            assert pages[1].images[0].image.getpixel((1, 1)) == (255, 0, 0)
        else:
            assert doc.removed >= 1


def test_scan_only_pdf_requires_explicit_permission(tmp_path):
    source = make_pdf(tmp_path, text=False, image="xobject")
    with pytest.raises(Reject):
        pdf.read(source, "pdf", Policy(images="strip"))
    allowed = pdf.read(source, "pdf", Policy(images="allow"))
    output = tmp_path / "restored.pdf"
    allowed.rebuild(allowed.texts, output)
    assert len(PdfReader(output).pages[0].images) == 1


def test_repeated_placements_of_one_image_consume_the_render_budget(tmp_path):
    source = tmp_path / "repeated.pdf"
    canvas = Canvas(str(source))
    img = ImageReader(Image.new("RGB", (100, 100), "red"))
    for x in (100, 210):
        canvas.drawImage(img, x, 100)
    canvas.save()
    assert len(PdfReader(source).pages[0].images) == 1
    with pytest.raises(Reject) as error:
        pdf.read(source, "pdf", Policy(images="allow", max_expanded_bytes=50_000))
    assert error.value.status == 413


@pytest.mark.parametrize("overlay", ["rectangle", "path", "stroke", "image", "inline", "invisible"])
def test_hidden_text_is_not_exposed_by_removing_or_reordering_artwork(tmp_path, overlay):
    source = tmp_path / "covered.pdf"
    canvas = Canvas(str(source))
    canvas.drawString(20, 400, "Public title")
    canvas.drawString(20, 350, "Private draft", mode=3 if overlay == "invisible" else 0)
    canvas.translate(15, 345)
    if overlay == "rectangle":
        canvas.rect(0, 0, 100, 20, stroke=0, fill=1)
    elif overlay == "path":
        path = canvas.beginPath()
        path.moveTo(0, 0)
        path.lineTo(100, 0)
        path.lineTo(100, 20)
        path.lineTo(0, 20)
        path.close()
        canvas.drawPath(path, stroke=0, fill=1)
    elif overlay == "stroke":
        canvas.setLineWidth(20)
        canvas.line(0, 10, 100, 10)
    elif overlay == "inline":
        canvas.drawInlineImage(Image.new("RGB", (10, 10)), 0, 0, 100, 20)
    elif overlay == "image":
        canvas.drawImage(ImageReader(Image.new("RGB", (10, 10))), 0, 0, 100, 20)
    canvas.save()
    assert "Private draft" in PdfReader(source).pages[0].extract_text()
    for action in ("allow", "strip"):
        with pytest.raises(Reject, match="hidden_pdf_text"):
            pdf.read(source, "pdf", Policy(images=action, unsupported_content="strip"))


def test_background_and_non_overlapping_graphics_still_allow_rebuilding(tmp_path):
    source = tmp_path / "report.pdf"
    canvas = Canvas(str(source))
    canvas.setFillColorRGB(0.9, 0.9, 0.9)
    canvas.rect(10, 385, 200, 35, stroke=0, fill=1)
    canvas.setFillColorRGB(0, 0, 0)
    canvas.drawString(20, 400, "Quarterly report")
    canvas.rect(10, 385, 200, 35, stroke=1, fill=0)
    canvas.rect(10, 100, 200, 35, stroke=0, fill=1)
    canvas.drawImage(ImageReader(Image.new("RGB", (10, 10))), 300, 385, 30, 30)
    canvas.save()
    doc = pdf.read(source, "pdf", Policy(images="allow"))
    output = tmp_path / "public.pdf"
    doc.rebuild(doc.texts, output)
    assert PdfReader(output).pages[0].extract_text().strip() == "Quarterly report"


def test_redaction_annotation_cannot_be_stripped_to_reveal_text(tmp_path):
    source = make_pdf(tmp_path)
    writer = PdfWriter(clone_from=source)
    redaction = Rectangle(rect=(10, 350, 190, 380))
    redaction[NameObject("/Subtype")] = NameObject("/Redact")
    writer.add_annotation(0, redaction)
    covered = tmp_path / "redacted.pdf"
    writer.write(covered)
    with pytest.raises(Reject, match="hidden_pdf_text"):
        pdf.read(covered, "pdf", Policy(unsupported_content="strip"))


@pytest.mark.parametrize("feature", ["attachment", "javascript", "encrypted"])
def test_refuse_embedded_files_actions_and_encryption_even_with_strip(tmp_path, feature):
    source = make_pdf(tmp_path)
    output = tmp_path / "changed.pdf"
    writer = PdfWriter(clone_from=source)
    if feature == "attachment":
        writer.add_attachment("appendix.txt", b"private")
    elif feature == "javascript":
        writer.add_open_action(JavaScript("void(0)"))
    else:
        writer.encrypt("password")
    writer.write(output)
    with pytest.raises(Reject):
        pdf.read(output, "pdf", Policy(unsupported_content="strip", images="allow"))


def test_unhandled_annotation_requires_explicit_stripping(tmp_path):
    source = tmp_path / "note.pdf"
    canvas = Canvas(str(source))
    canvas.drawString(10, 10, "Report")
    canvas.textAnnotation("private@example.org", Rect=(10, 10, 30, 30))
    canvas.save()
    with pytest.raises(Reject):
        pdf.read(source, "pdf", Policy())
    stripped = pdf.read(source, "pdf", Policy(unsupported_content="strip"))
    result = tmp_path / "out.pdf"
    stripped.rebuild(stripped.texts, result)
    page = PdfReader(result).pages[0]
    assert not page.annotations and stripped.removed >= 1
    assert page.extract_text().strip() == "Report"


def test_corrupt_pdf_and_resource_caps(tmp_path):
    source = make_pdf(tmp_path, second_page=True)
    for limit in ("max_chars", "max_elements", "max_expanded_bytes"):
        with pytest.raises(Reject) as error:
            pdf.read(source, "pdf", Policy(**{limit: 1}))
        assert error.value.status == 413
    source.write_bytes(b"%PDF-1.7\ntruncated")
    with pytest.raises(Reject):
        pdf.read(source, "pdf", Policy())


def test_unreferenced_image_in_resources_cannot_bypass_block(tmp_path):
    source = make_pdf(tmp_path, image="xobject")
    writer = PdfWriter(clone_from=source)
    page = writer.pages[0]
    stream = page.get_contents()
    stream.operations = [(args, op) for args, op in stream.operations if op != b"Do"]
    page.replace_contents(stream)
    path = tmp_path / "orphan-image.pdf"
    writer.write(path)
    with pytest.raises(Reject):
        pdf.read(path, "pdf", Policy())
    stripped = pdf.read(path, "pdf", Policy(images="strip"))
    assert stripped.images == 1 and stripped.removed >= 1


def test_unknown_drawing_command_is_not_silently_discarded(tmp_path):
    source = make_pdf(tmp_path)
    writer = PdfWriter(clone_from=source)
    page = writer.pages[0]
    stream = DecodedStreamObject()
    stream.set_data(page.get_contents().get_data() + b"\ncustomPaint\n")
    page[NameObject("/Contents")] = stream
    path = tmp_path / "unknown.pdf"
    writer.write(path)
    with pytest.raises(Reject):
        pdf.read(path, "pdf", Policy())
    stripped = pdf.read(path, "pdf", Policy(unsupported_content="strip"))
    assert stripped.removed >= 1
    result = tmp_path / "static.pdf"
    stripped.rebuild(stripped.texts, result)
    assert b"customPaint" not in PdfReader(result).pages[0].get_contents().get_data()
