"""Verify the subprocess boundary with genuine files and deterministic masking."""
import asyncio
import base64
import configparser
import csv
import json
import tomllib
from xml.etree import ElementTree
from zipfile import ZipFile

import docx
import openpyxl
import pptx
import pytest
import yaml
from PIL import Image
from pypdf import PdfReader
from reportlab.pdfgen.canvas import Canvas

from docker.pii_documents.contracts import Policy, Reject
from docker.pii_documents.pipeline import inspect_files


EMAIL = "user@example.org"
MASK = "<EMAIL_1>"
CONTACT = f"Contact {EMAIL}"
EXPECTED = f"Contact {MASK}"


def roundtrip(tmp_path, sources, *, policy=Policy(), images=0):
    async def run():
        files = [(path, path.suffix[1:]) for path in sources]
        async with inspect_files(files, policy, tmp_path) as batch:
            replacements = []
            for path, doc in zip(sources, batch.documents, strict=True):
                assert doc.images == images, path
                assert any(EMAIL in block for block in doc.texts), path
                replacements.append([s.replace(EMAIL, MASK) for s in doc.texts])
            results = await batch.rebuild(replacements)
            return {file.suffix: file for file in results}

    return asyncio.run(run())


@pytest.mark.parametrize("ext", ["csv", "tsv"])
def test_text_and_structured_formats(tmp_path, ext):
    delimiter = "," if ext == "csv" else "\t"
    inputs = {
        "txt": CONTACT,
        "py": f'print("{CONTACT}")\n',
        "md": f"**{CONTACT}**",
        "rst": CONTACT,
        ext: f'id{delimiter}address\n42{delimiter}"{CONTACT}"',
        "json": json.dumps({"address": CONTACT}),
        "yaml": f"address: {CONTACT}",
        "xml": f"<address>{CONTACT}</address>",
        "toml": f'address = "{CONTACT}"',
        "ini": f"[user]\naddress = {CONTACT}",
    }
    files = []
    for suffix, data in inputs.items():
        path = tmp_path / f"source.{suffix}"
        path.write_bytes(data.encode())
        files.append(path)
    result = roundtrip(tmp_path, files)
    content = {suffix: file.read_text(encoding="utf-8") for suffix, file in result.items()}
    assert all(EMAIL not in value for value in content.values())
    assert content[".txt"] == content[".rst"] == EXPECTED
    assert content[".py"] == f'print("{EXPECTED}")\n'
    assert content[".md"].strip() == f"**{EXPECTED}**"
    assert list(csv.reader(content[f".{ext}"].splitlines(), delimiter=delimiter)) == [
        ["id", "address"], ["42", EXPECTED]]
    for suffix, parse in [(".json", json.loads), (".yaml", yaml.safe_load), (".toml", tomllib.loads)]:
        assert parse(content[suffix]) == {"address": EXPECTED}
    assert ElementTree.fromstring(content[".xml"]).text == EXPECTED
    config = configparser.ConfigParser()
    config.read_string(content[".ini"])
    assert config["user"]["address"] == EXPECTED


def mixed_documents(tmp_path):
    picture = tmp_path / "picture.png"
    Image.new("RGB", (10, 10), "green").save(picture)
    word = docx.Document()
    word.add_paragraph(CONTACT)
    word.add_picture(str(picture))
    slides = pptx.Presentation()
    slide = slides.slides.add_slide(slides.slide_layouts[6])
    slide.shapes.add_textbox(0, 0, 3_000_000, 500_000).text = CONTACT
    slide.shapes.add_picture(str(picture), 0, 500_000)
    book = openpyxl.Workbook()
    book.active["A1"] = CONTACT
    book.active.add_image(openpyxl.drawing.image.Image(picture), "B1")
    files = []
    for ext, doc in [("docx", word), ("pptx", slides), ("xlsx", book)]:
        path = tmp_path / f"source.{ext}"
        doc.save(path)
        files.append(path)
    pdf = tmp_path / "source.pdf"
    canvas = Canvas(str(pdf))
    canvas.drawString(10, 500, CONTACT)
    canvas.drawImage(str(picture), 100, 100)
    canvas.save()
    markdown = tmp_path / "source.md"
    data = base64.b64encode(picture.read_bytes()).decode()
    markdown.write_text(f"{CONTACT}\n\n![pic](data:image/png;base64,{data})", encoding="utf-8")
    return [*files, pdf, markdown]


def test_blocked_image_aborts_batch_before_rebuild(tmp_path):
    clean = tmp_path / "first.txt"
    clean.write_text("plain", encoding="utf-8")
    attachment = tmp_path / "second.md"
    attachment.write_text("![photo](photo.png)", encoding="utf-8")
    with pytest.raises(Reject, match="images_blocked"):
        roundtrip(tmp_path, [clean, attachment])
    assert not list(tmp_path.glob("rebuilt-*"))


@pytest.mark.parametrize("mode,count", [("allow", 1), ("strip", 0)])
def test_text_is_masked_independently_of_image_policy(tmp_path, mode, count):
    files = mixed_documents(tmp_path)
    result = roundtrip(tmp_path, files, policy=Policy(images=mode), images=1)
    assert docx.Document(result[".docx"]).paragraphs[0].text == EXPECTED
    slide = pptx.Presentation(result[".pptx"]).slides[0]
    assert EXPECTED in [shape.text for shape in slide.shapes if shape.has_text_frame]
    assert openpyxl.load_workbook(result[".xlsx"]).active["A1"].value == EXPECTED
    for ext in (".docx", ".pptx", ".xlsx"):
        with ZipFile(result[ext]) as package:
            assert sum("/media/" in name for name in package.namelist()) == count
            assert all(EMAIL.encode() not in package.read(name) for name in package.namelist())
    page = PdfReader(result[".pdf"]).pages[0]
    assert page.extract_text().strip() == EXPECTED
    assert len(page.images) == count
    data = result[".md"].read_text(encoding="utf-8")
    assert EXPECTED in data and EMAIL not in data
    assert data.count("data:image/png;base64,") == count
