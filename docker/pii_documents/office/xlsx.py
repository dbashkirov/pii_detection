"""Static Excel workbooks. Do not copy formulas, source styles or hidden cells."""
from io import BytesIO

from openpyxl import Workbook
from openpyxl.drawing.image import Image
from openpyxl.styles import Font
from openpyxl.styles.numbers import BUILTIN_FORMATS
from openpyxl.utils import coordinate_to_tuple, get_column_letter, range_boundaries

from ..contracts import Reject
from .package import A, R, local

X = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
D = "{http://schemas.openxmlformats.org/drawingml/2006/spreadsheetDrawing}"


def _strings(element):
    return "".join(node.text or "" for node in element.iter(X + "t"))


def _styles(pkg):
    if "xl/styles.xml" not in pkg.parts:
        return [(None, None)]
    root = pkg.xml("xl/styles.xml")
    fonts = [Font(bold=font.find(X + "b") is not None, italic=font.find(X + "i") is not None)
             for font in root.findall(f"{X}fonts/{X}font")]
    return [(fonts[int(style.get("fontId", 0))] if fonts else None,
             BUILTIN_FORMATS.get(int(style.get("numFmtId", 0))))
            for style in root.findall(f"{X}cellXfs/{X}xf")] or [(None, None)]


def _picture_anchors(pkg, filename):
    for anchor in pkg.xml(filename):
        start = anchor.find(D + "from")
        blip = anchor.find(f"{D}pic/{D}blipFill/{A}blip")
        if start is None or blip is None:
            pkg.unsupported()
            continue
        row = 1 + int(start.findtext(D + "row"))
        col = 1 + int(start.findtext(D + "col"))
        if not (1 <= row <= 1048576 and 1 <= col <= 16384):
            raise Reject("invalid_image_anchor")
        image = pkg.image(filename, blip)
        if image:
            yield f"{get_column_letter(col)}{row}", image


def _cells(pkg, root, strings, hidden):
    for row in root.findall(f"{X}sheetData/{X}row"):
        if row.get("hidden") in {"1", "true"}:
            pkg.removed += 1
            continue
        for cell in row:
            if cell.tag != X + "c":
                pkg.unsupported()
                continue
            for child in cell:
                if child.tag not in {X + "is", X + "v", X + "f"}:
                    pkg.unsupported()
            coordinate = cell.attrib["r"]
            y, x = coordinate_to_tuple(coordinate)
            if not (1 <= y <= 1048576 and 1 <= x <= 16384):
                raise Reject("invalid_sheet_coordinate")
            if x in hidden:
                pkg.removed += 1
                continue
            kind = cell.get("t", "n")
            value = cell.findtext(X + "v")
            if cell.find(X + "f") is not None:
                if not value:
                    raise Reject("formula_without_cached_value")
                pkg.removed += 1
            if kind == "s":
                value = strings[int(value)]
            elif kind == "inlineStr":
                value = _strings(cell)
            elif kind not in {"str", "b", "n", "d", "e"}:
                pkg.unsupported()
                continue
            if value:
                yield coordinate, kind, pkg.text(value), int(cell.get("s", 0))


def _sheet(pkg, path, strings):
    root = pkg.xml(path)
    for child in root:
        if local(child.tag) in {"hyperlinks", "conditionalFormatting", "dataValidations", "headerFooter",
                               "autoFilter", "sheetProtection", "legacyDrawing", "tableParts"}:
            pkg.removed += 1
        elif local(child.tag) not in {"sheetPr", "dimension", "sheetViews", "sheetFormatPr", "cols",
                                     "sheetData", "mergeCells", "drawing", "pageMargins", "pageSetup",
                                     "printOptions", "rowBreaks", "colBreaks", "ignoredErrors"}:
            pkg.unsupported()
    hidden, widths, total_width = set(), {}, 0
    for col in root.findall(f"{X}cols/{X}col"):
        left, right = int(col.attrib["min"]), int(col.attrib["max"])
        if not (1 <= left <= right <= 16384):
            raise Reject("invalid_sheet_coordinate")
        total_width += right - left + 1
        if total_width > 16384:
            raise Reject("sheet_columns_limit", 413)
        if col.get("hidden") in {"1", "true"}:
            hidden.update(range(left, right + 1))
        elif left == right and "width" in col.attrib:
            widths[get_column_letter(left)] = min(255, max(1, float(col.attrib["width"])))
    images = []
    for drawing in root.findall(X + "drawing"):
        filename = pkg.related(path, drawing.attrib[R + "id"])
        images.extend(_picture_anchors(pkg, filename))
    merges = []
    for merge in root.findall(f"{X}mergeCells/{X}mergeCell"):
        ref = merge.attrib["ref"]
        a, b, c, d = range_boundaries(ref)
        if not (1 <= a <= c <= 16384 and 1 <= b <= d <= 1048576):
            raise Reject("invalid_sheet_coordinate")
        pkg.reserve_cells((c - a + 1) * (d - b + 1))
        if len(merges) >= 1000:
            raise Reject("sheet_merge_limit", 413)
        merges.append(ref)
    return list(_cells(pkg, root, strings, hidden)), images, widths, merges


def parse(pkg):
    strings = [_strings(item) for item in pkg.xml("xl/sharedStrings.xml")] if "xl/sharedStrings.xml" in pkg.parts else []
    styles = _styles(pkg)
    root = pkg.xml(pkg.root)
    sheets = []
    for item in root.findall(f"{X}sheets/{X}sheet"):
        if item.get("state", "visible") != "visible":
            pkg.removed += 1
            continue
        filename = pkg.related(pkg.root, item.attrib[R + "id"])
        sheets.append((pkg.text(item.attrib["name"]), *_sheet(pkg, filename, strings)))
    if not sheets:
        raise Reject("empty_workbook")

    def write(values, output):
        book = Workbook()
        book.remove(book.active)
        for title, cells, images, widths, merges in sheets:
            name = values[title]
            if not name or len(name) > 31 or name in book.sheetnames:
                raise Reject("invalid_sheet_title")
            ws = book.create_sheet(name)
            for column, width in widths.items():
                ws.column_dimensions[column].width = width
            for coordinate, kind, idx, style in cells:
                value = values[idx]
                original = value == pkg.texts[idx]
                target = ws[coordinate]
                if original and kind == "n":
                    target.value = float(value) if set(value) & set("eE.") else int(value)
                elif original and kind == "b":
                    target.value = value in {"1", "true"}
                else:
                    if len(value) > 32767:
                        raise Reject("sheet_cell_limit", 413)
                    target.value = value
                    target.data_type = "s"  # never turn a literal '=' into a formula
                font, number_format = styles[style]
                if font:
                    target.font = font
                if number_format and original:
                    target.number_format = number_format
            for area in merges:
                ws.merge_cells(area)
            for position, blob in images:
                ws.add_image(Image(BytesIO(blob)), position)
        book.save(output)

    return write
