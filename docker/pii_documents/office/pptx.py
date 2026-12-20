"""Build a static deck on a blank layout. Never copy slide parts or master XML."""
from io import BytesIO

from pptx import Presentation
from pptx.enum.text import MSO_AUTO_SIZE
from pptx.util import Inches, Pt

from ..contracts import Reject
from .package import A, R

P = "{http://schemas.openxmlformats.org/presentationml/2006/main}"


def _text(root):
    return "\n".join("".join("\n" if item.tag == A + "br" else item.text or ""
                             for item in p.iter() if item.tag in {A + "t", A + "br"})
                     for p in root.iter(A + "p"))


def _geometry(node, transform, ordinal):
    xfrm = node.find(f"{P}spPr/{A}xfrm")
    if xfrm is None:
        xfrm = node.find(P + "xfrm")
    if xfrm is None:
        xfrm = node.find(f"{P}grpSpPr/{A}xfrm")
    if xfrm is None:
        # Title placeholders inherit their coordinates from a discarded master.
        return (Inches(0.5), Inches(0.4 + ordinal), Inches(9), Inches(1)), transform
    offset, extent = xfrm.find(A + "off"), xfrm.find(A + "ext")
    dx, dy, sx, sy = transform
    x, y = dx + sx * int(offset.attrib["x"]), dy + sy * int(offset.attrib["y"])
    width, height = sx * int(extent.attrib["cx"]), sy * int(extent.attrib["cy"])
    bounds = tuple(round(v) for v in (x, y, width, height))
    if min(width, height) < 0 or max(map(abs, bounds)) > 2**31 - 1:
        raise Reject("invalid_slide_geometry")
    if node.tag == P + "grpSp":
        origin, size = xfrm.find(A + "chOff"), xfrm.find(A + "chExt")
        a, b = width / max(1, int(size.attrib["cx"])), height / max(1, int(size.attrib["cy"]))
        transform = x - int(origin.attrib["x"]) * a, y - int(origin.attrib["y"]) * b, a, b
    return bounds, transform


def _shapes(pkg, part, tree, transform=(0, 0, 1, 1)):
    ordinal = 0
    for shape in tree:
        if shape.tag in {P + "nvGrpSpPr", P + "grpSpPr", P + "cxnSp"}:
            continue
        if shape.tag not in {P + "grpSp", P + "pic", P + "sp", P + "graphicFrame"}:
            pkg.unsupported()
            continue
        box, child_transform = _geometry(shape, transform, ordinal)
        ordinal += 1
        if shape.tag == P + "grpSp":
            yield from _shapes(pkg, part, shape, child_transform)
        elif shape.tag == P + "pic":
            image = pkg.image(part, shape.find(f"{P}blipFill/{A}blip"))
            if image:
                yield "image", box, image
        elif shape.tag == P + "sp":
            label = _text(shape)
            if label:
                props = shape.find(".//" + A + "rPr")
                size = int(props.get("sz", 1800)) / 100 if props is not None else 18
                bold = props is not None and props.get("b") in {"true", "1"}
                yield "text", box, (pkg.text(label), size, bold)
            else:
                pkg.removed += 1
        elif (table := shape.find(".//" + A + "tbl")) is not None:
            rows = [[pkg.text(_text(cell)) for cell in row.findall(A + "tc")]
                    for row in table.findall(A + "tr")]
            if not rows or not rows[0] or len(set(map(len, rows))) != 1:
                raise Reject("invalid_slide_table")
            yield "table", box, rows
        else:
            pkg.unsupported()


def _notes(pkg, part):
    indices = []
    for shape in pkg.xml(part).iter(P + "sp"):
        placeholder = shape.find(f"{P}nvSpPr/{P}nvPr/{P}ph")
        if placeholder is not None and placeholder.get("type") != "body":
            continue
        text = _text(shape)
        if text:
            indices.append(pkg.text(text))
    return indices


def parse(pkg):
    root = pkg.xml(pkg.root)
    size = root.find(P + "sldSz")
    dimensions = int(size.attrib["cx"]), int(size.attrib["cy"])
    slides = []
    for item in root.findall(f"{P}sldIdLst/{P}sldId"):
        part = pkg.related(pkg.root, item.attrib[R + "id"])
        slide = pkg.xml(part)
        if slide.get("show") in {"0", "false"}:
            pkg.removed += 1
            continue
        content = slide.find(P + "cSld")
        for child in content:
            if child.tag not in {P + "spTree", P + "bg", P + "extLst"}:
                pkg.unsupported()
        shapes = []
        background = content.find(f"{P}bg//{A}blip")
        if background is not None:
            image = pkg.image(part, background)
            if image:
                shapes.append(("image", (0, 0, *dimensions), image))
        shapes.extend(_shapes(pkg, part, content.find(P + "spTree")))
        target = pkg.related_notes.get(part)
        notes = _notes(pkg, target) if target else []
        slides.append((shapes, notes))

    def write(values, output):
        deck = Presentation()
        deck.slide_width, deck.slide_height = dimensions
        for shapes, notes in slides:
            slide = deck.slides.add_slide(deck.slide_layouts[6])
            slide.shapes.turbo_add_enabled = True
            for kind, box, data in shapes:
                if kind == "text":
                    idx, size, bold = data
                    frame = slide.shapes.add_textbox(*box).text_frame
                    frame.text = values[idx]
                    frame.word_wrap = True
                    frame.auto_size = MSO_AUTO_SIZE.TEXT_TO_FIT_SHAPE
                    for paragraph in frame.paragraphs:
                        paragraph.font.size = Pt(max(1, min(400, size)))
                        paragraph.font.bold = bold
                elif kind == "table":
                    table = slide.shapes.add_table(len(data), len(data[0]), *box).table
                    for row, indices in zip(table.rows, data):
                        for cell, index in zip(row.cells, indices):
                            cell.text = values[index]
                else:
                    slide.shapes.add_picture(BytesIO(data), *box)
            if notes:
                slide.notes_slide.notes_text_frame.text = "\n".join(values[i] for i in notes)
        deck.save(output)

    return write
