"""WordprocessingML subset. A paragraph is a single recognition unit across runs."""
from io import BytesIO

from docx import Document as Word
from docx.shared import Emu, Inches

from ..contracts import Reject
from .package import A, R, local

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"


def _on(run, name):
    option = run.find(f"{W}rPr/{W}{name}")
    return option is not None and option.get(W + "val") not in {"0", "false", "off"}


def _paragraph(pkg, part, p):
    chunks, pictures = [], []
    bold = italic = False

    def visit(node):
        nonlocal bold, italic
        if node.tag == W + "r":
            if _on(node, "vanish") or _on(node, "webHidden"):
                pkg.removed += 1
                return
            if not chunks:
                bold, italic = _on(node, "b"), _on(node, "i")
        for child in node:
            if child.tag in {W + "r", W + "hyperlink", W + "ins", W + "smartTag", W + "moveTo"}:
                visit(child)
            elif child.tag == W + "t":
                chunks.append(child.text or "")
            elif child.tag == W + "tab":
                chunks.append("\t")
            elif child.tag in {W + "br", W + "cr"}:
                chunks.append("\n")
            elif child.tag == W + "drawing":
                blip = child.find(".//" + A + "blip")
                if blip is None:
                    pkg.unsupported()
                    continue
                image = pkg.image(part, blip)
                if image:
                    size = child.find(".//" + WP + "extent")
                    width = Emu(min(int(size.get("cx")), Inches(6))) if size is not None else Inches(4)
                    pictures.append((image, width))
            elif local(child.tag) in {"del", "moveFrom", "instrText", "fldChar"}:
                pkg.removed += 1
            elif local(child.tag) not in {
                "pPr", "rPr", "bookmarkStart", "bookmarkEnd", "proofErr", "lastRenderedPageBreak",
                "commentRangeStart", "commentRangeEnd", "commentReference", "permStart", "permEnd",
            }:
                pkg.unsupported()

    visit(p)
    index = pkg.text("".join(chunks)) if chunks else None
    style = p.find(f"{W}pPr/{W}pStyle")
    heading = style.get(W + "val", "") if style is not None else ""

    def render(paragraph, values):
        if heading in {f"Heading{i}" for i in range(1, 10)}:
            paragraph.style = "Heading " + heading[-1]
        if index is not None:
            run = paragraph.add_run(values[index])
            if bold:
                run.bold = True
            if italic:
                run.italic = True
        for image, width in pictures:
            paragraph.add_run().add_picture(BytesIO(image), width=width)

    return render


def _contents(pkg, part, element):
    items = []
    for child in element:
        if child.tag == W + "p":
            items.append(_paragraph(pkg, part, child))
        elif child.tag == W + "tbl":
            rows = [[_contents(pkg, part, cell) for cell in row.findall(W + "tc")]
                    for row in child.findall(W + "tr")]
            if not rows or not all(rows):
                raise Reject("invalid_word_table")
            columns = max(map(len, rows))
            pkg.reserve_cells(len(rows) * columns)
            items.append((rows, columns))
        elif local(child.tag) not in {"tcPr", "sectPr", "bookmarkStart", "bookmarkEnd", "proofErr"}:
            pkg.unsupported()
    return items


def _render(container, items, values, first=None):
    for item in items:
        if callable(item):
            item(first if first is not None else container.add_paragraph(), values)
        else:
            rows, columns = item
            table = container.add_table(rows=len(rows), cols=columns, width=Inches(6)) if hasattr(
                container, "is_linked_to_previous") else container.add_table(rows=len(rows), cols=columns)
            table.style = "Table Grid"
            for row, specs in zip(table.rows, rows):
                for cell, cellspec in zip(row.cells, specs):
                    _render(cell, cellspec, values, cell.paragraphs[0])
        first = None


def parse(pkg):
    body = pkg.xml(pkg.root).find(W + "body")
    if body is None:
        raise Reject("invalid_word_body")
    items = _contents(pkg, pkg.root, body)
    margins = {"header": [], "footer": []}
    visited = set()
    for region in margins:
        for ref in body.iter(W + region + "Reference"):
            name = pkg.related(pkg.root, ref.attrib[R + "id"])
            if name not in visited:
                margins[region].extend(_contents(pkg, name, pkg.xml(name)))
                visited.add(name)
    pkg.removed += len(pkg.parts - visited - {pkg.root})

    def write(values, output):
        doc = Word()
        _render(doc, items, values)
        for region, content in margins.items():
            if content:
                container = getattr(doc.sections[0], region)
                _render(container, content, values, container.paragraphs[0])
        doc.save(output)

    return write
