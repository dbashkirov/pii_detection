"""Read only explicitly supported parts. No source XML goes to a writer."""
import posixpath
import re
from urllib.parse import unquote
from zipfile import ZipFile

from defusedxml import ElementTree

from ..contracts import Policy, Reject
from ..images import clean_image
from ..text import check_text


R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
ROOT = {"docx": "word/document.xml", "xlsx": "xl/workbook.xml", "pptx": "ppt/presentation.xml"}
CONTENT = {"docx": "wordprocessingml.document", "xlsx": "spreadsheetml.sheet",
           "pptx": "presentationml.presentation"}
PARTS = {
    "docx": re.compile(r"(?:header|footer)\d+\.xml"),
    "xlsx": re.compile(r"(?:worksheets/sheet\d+|sharedStrings|styles|drawings/drawing\d+)\.xml"),
    "pptx": re.compile(r"(?:slides/slide|notesSlides/notesSlide)\d+\.xml"),
}
# Never copied. Includes parts produced by the standard library templates.
DISCARD = re.compile(
    r"docProps/(?:app|core|custom)\.xml|docProps/thumbnail\.(?:jpeg|jpg|png)|"
    r"customXml/item(?:Props)?\d+\.xml|"
    r"(?:word|xl|ppt)/(?:theme/theme\d+\.xml|printerSettings/printerSettings\d+\.bin)|"
    r"word/(?:styles|stylesWithEffects|settings|webSettings|fontTable|numbering|comments\w*|people)\.xml|"
    r"xl/(?:calcChain\.xml|tables/table\d+\.xml|comments\d+\.xml|comments/comment\d+\.xml|drawings/commentsDrawing\d+\.vml)|"
    r"ppt/(?:slideMasters/slideMaster\d+|notesMasters/notesMaster\d+|slideLayouts/slideLayout\d+|"
    r"handoutMasters/handoutMaster\d+|presProps|viewProps|tableStyles|comments/comment\d+|commentAuthors)\.xml"
)
FORBIDDEN = re.compile(r"/(?:embeddings|activex|externallinks|macrosheets)/|vbaproject|macroenabled", re.I)


def local(tag):
    return tag.rsplit("}", 1)[-1]


class Package:
    def __init__(self, source: ZipFile, ext: str, policy: Policy):
        self.policy = policy
        self.source = source
        self.root = ROOT[ext]
        self.parts = set()
        self.targets = {}
        self.texts = []
        self.remaining = policy.max_chars
        self.removed = 0
        self.media = {}
        self.used_media = set()
        self.related_notes = {}
        self.nodes = 0
        self.table_cells = 0
        self.image_bytes = 0
        self._inspect(ext)

    def unsupported(self):
        if self.policy.unsupported_content != "strip":
            raise Reject("unsupported_office_content")
        self.removed += 1

    def reserve_cells(self, count):
        # A sparse source can grow into a large rectangular output.
        self.table_cells += count
        if self.table_cells > self.policy.max_elements:
            raise Reject("office_table_limit", 413)

    def text(self, value):
        check_text(value)
        self.remaining -= len(value)
        if self.remaining < 0 or len(self.texts) >= self.policy.max_elements:
            raise Reject("office_text_limit", 413)
        self.texts.append(value)
        return len(self.texts) - 1

    def xml(self, name):
        # Bound actual reads, node count and nesting before making a full DOM.
        if self.source.getinfo(name).file_size > 32 << 20:
            raise Reject("office_xml_limit", 413)
        with self.source.open(name) as stream:
            events = ElementTree.iterparse(stream, ("start", "end"), forbid_dtd=True)
            level = 0
            for event, node in events:
                if event == "end":
                    level -= 1
                    continue
                level += 1
                self.nodes += 1
                if level > 64 or self.nodes > self.policy.max_elements * 12:
                    raise Reject("office_xml_limit", 413)
                if local(node.tag) in {"oleObject", "OLEObject", "altChunk", "control"}:
                    raise Reject("office_embedded_object")
            return events.root

    def _inspect(self, ext):
        members = self.source.infolist()
        if (len(members) > min(self.policy.max_elements, 10000)
                or sum(m.file_size for m in members) > self.policy.max_expanded_bytes):
            raise Reject("office_expansion_limit", 413)
        names = set()
        for item in members:
            name = item.filename
            if (item.flag_bits & 1 or name in names or "\\" in name or name.startswith("/")
                    or posixpath.normpath(name) != name.rstrip("/")):
                raise Reject("invalid_office_package")
            names.add(name)
            if FORBIDDEN.search("/" + name):
                raise Reject("office_embedded_object")
        if not {"[Content_Types].xml", "_rels/.rels", self.root} <= names:
            raise Reject("invalid_office_format")
        content = self.xml("[Content_Types].xml")
        expected = "application/vnd.openxmlformats-officedocument." + CONTENT[ext] + ".main+xml"
        types = [e.get("ContentType") for e in content if e.get("PartName") == "/" + self.root]
        if types != [expected] or any(re.search("vba|macroenabled|oleobject|activex", e.get("ContentType", ""), re.I)
                                      for e in content):
            raise Reject("invalid_office_format")

        folder = self.root.split("/")[0] + "/"
        decoded_size = 0
        for item in members:
            name = item.filename
            if item.is_dir() or name == "[Content_Types].xml":
                continue
            if name.endswith(".rels") and "_rels/" in name:
                self._relationships(name)
            elif name == self.root or (name.startswith(folder) and PARTS[ext].fullmatch(name[len(folder):])):
                self.parts.add(name)
            elif name.startswith(folder + "media/") and name.lower().endswith((".png", ".jpeg", ".jpg", ".webp")):
                # Block/strip only needs the inventory, never decompress the media.
                if self.policy.images == "allow" and item.file_size > self.policy.max_bytes:
                    raise Reject("office_media_limit", 413)
                raw = self.source.read(item) if self.policy.images == "allow" else b""
                image = clean_image(raw, self.policy)
                decoded_size += len(image or b"")
                if decoded_size > self.policy.max_bytes:
                    raise Reject("office_media_limit", 413)
                self.media[name] = image
            elif DISCARD.fullmatch(name):
                if "comment" in name.lower():
                    self.removed += 1
            else:
                self.unsupported()
        if self.root not in self.targets.values():
            raise Reject("invalid_office_format")

    def _relationships(self, part):
        base, _, file = part.rpartition("_rels/")
        origin = base + file.removesuffix(".rels")
        for entry in self.xml(part):
            kind = entry.attrib["Type"].rsplit("/", 1)[-1]
            target = unquote(entry.attrib["Target"])
            if kind in {"oleObject", "package", "control", "vbaProject", "externalLink", "externalLinkPath"}:
                raise Reject("office_embedded_object")
            if entry.get("TargetMode") == "External":
                if kind != "hyperlink":
                    raise Reject("external_office_content")
                self.removed += 1
                continue
            if ":" in target or "\\" in target or target.startswith("//"):
                raise Reject("invalid_office_reference")
            target = posixpath.normpath(posixpath.join(base, target)).lstrip("/")
            key = (origin, entry.attrib["Id"])
            if key in self.targets or target.startswith("../"):
                raise Reject("invalid_office_reference")
            self.targets[key] = target
            if kind == "notesSlide":
                self.related_notes[origin] = target

    def related(self, origin, rid):
        name = self.targets[origin, rid]
        if name not in self.parts:
            raise Reject("invalid_office_reference")
        return name

    def image(self, origin, blip):
        name = self.targets[origin, blip.attrib[R + "embed"]]
        if name not in self.media:
            self.unsupported()
            return None
        self.used_media.add(name)
        self.image_bytes += len(self.media[name] or b"")
        if self.image_bytes > self.policy.max_bytes:
            raise Reject("office_media_limit", 413)
        return self.media[name]

    def finish(self):
        self.removed += len(self.media.keys() - self.used_media)
        self.removed += sum(value is None for name, value in self.media.items() if name in self.used_media)
        if not any(self.texts) and not any(self.media[name] for name in self.used_media):
            raise Reject("no_office_content")
