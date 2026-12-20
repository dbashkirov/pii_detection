"""Rebuild data from decoded scalars. Never fall back to the original bytes."""
import configparser
import datetime
import io
import json
import math
import re
import tomllib
from pathlib import Path
from xml.etree import ElementTree

import tomli_w
import yaml
from defusedxml import ElementTree as SafeXML
from defusedxml.common import DefusedXmlException

from .contracts import Document, Policy, Reject
from .text import check_text, decode


def _unique(items):
    result = {}
    for key, value in items:
        if not isinstance(key, str) or key in result:
            raise Reject("invalid_mapping_key")
        result[key] = value
    return result


class _Yaml(yaml.SafeLoader):
    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise Reject("yaml_alias")
        return super().compose_node(parent, index)

    def construct_mapping(self, node, deep=False):
        return _unique(self.construct_pairs(node, deep))


def _ini(data: str):
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read_string(data)
    if parser.defaults():
        raise Reject("ini_inheritance")
    return {section: dict(parser[section]) for section in parser.sections()}


def _write_ini(data):
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str
    parser.read_dict(data)
    buffer = io.StringIO()
    parser.write(buffer)
    return buffer.getvalue()


def _mapping(data: str, ext: str):
    if ext == "json":
        return json.loads(data, object_pairs_hook=_unique), lambda obj: json.dumps(obj, ensure_ascii=False)
    if ext in ("yaml", "yml"):
        return yaml.load(data, Loader=_Yaml), lambda obj: yaml.safe_dump(obj, allow_unicode=True, sort_keys=False)
    if ext == "ini":
        return _ini(data), _write_ini
    if ext == "toml":
        return tomllib.loads(data), tomli_w.dumps
    raise Reject("unsupported_format")


def _map_tree(item, field, key="", depth=0):
    if depth > 64:
        raise Reject("document_too_deep", 413)
    if isinstance(item, dict):
        return {field(k, locked=True): _map_tree(v, field, k, depth + 1) for k, v in item.items()}
    if isinstance(item, list):
        return [_map_tree(v, field, key, depth + 1) for v in item]
    if isinstance(item, str):
        return field(item, key)
    # A textual pseudonym would change a typed scalar. Reject that transformation.
    if isinstance(item, float) and not math.isfinite(item):
        raise Reject("nonfinite_number")
    if item is not None and not isinstance(item, (bool, int, float, datetime.date, datetime.time)):
        raise Reject("unsupported_scalar")
    field(str(item), key, locked=True)
    return item


def _xml(data: str, policy: Policy):
    if re.search(r"<\?(?!xml\s)", data):
        raise Reject("xml_instruction")
    root = SafeXML.fromstring(data, forbid_dtd=True)
    removed = data.count("<!--")
    for node in root.iter():
        if "{" in node.tag or node.tag.lower() in ("script", "svg", "html", "image"):
            raise Reject("unsupported_xml_element")
        for attr in tuple(node.attrib):
            if "{" in attr or attr.lower() in ("src", "href"):
                if policy.unsupported_content != "strip":
                    raise Reject("unsupported_xml_attribute")
                del node.attrib[attr]
                removed += 1
    return root, removed


def _map_xml(node, field, depth=0):
    if depth > 64:
        raise Reject("document_too_deep", 413)
    result = ElementTree.Element(field(node.tag, locked=True))
    for name, value in node.attrib.items():
        result.set(field(name, locked=True), field(value, name))
    if node.text is not None:
        result.text = field(node.text, node.tag)
    for child in node:
        result.append(_map_xml(child, field, depth + 1))
    if node.tail is not None:
        result.tail = field(node.tail)
    return result


def read(source: Path, ext: str, policy: Policy) -> Document:
    data, _, _ = decode(source, policy)
    texts = []
    total = 0

    def field(value, key="", locked=False, replacements=None):
        nonlocal total
        if locked and value.lower() in ("file_data", "input_file", "image_url"):
            raise Reject("embedded_data")
        check_text(value)
        prefix = key + ": " if 0 < len(key) <= 64 and key.isidentifier() else ""
        # Retain assignment context for short secrets, without hiding decoded
        # Unicode or embedded newlines from analysis behind serialization escapes.
        quote = '"' if prefix and not locked else ""
        prefix += quote
        if replacements is None:
            total += len(prefix) + len(value) + len(quote)
            if total > policy.max_chars or len(texts) >= policy.max_elements:
                raise Reject("document_too_large", 413)
            texts.append(prefix + value + quote)
            return value
        new = next(replacements)
        if not new.startswith(prefix) or not new.endswith(quote) or (locked and new != prefix + value):
            raise Reject("changed_structural_field")
        check_text(new)
        return new[len(prefix):len(new) - len(quote)]

    try:
        if ext == "xml":
            root, removed = _xml(data, policy)
            transform = _map_xml
        else:
            root, dump = _mapping(data, ext)
            transform = _map_tree
            removed = len(re.findall(r"(?m)^[ \t]*[#;]", data)) if ext != "json" else 0
        transform(root, field)
    except (ValueError, RecursionError, TypeError, configparser.Error, yaml.YAMLError,
            DefusedXmlException, ElementTree.ParseError):
        raise Reject("invalid_structured_document") from None

    def write(values: list[str], output: Path):
        replacements = iter(values)
        try:
            updated = transform(root, lambda *args, **kw: field(*args, **kw, replacements=replacements))
            if ext == "xml":
                result = ElementTree.tostring(updated, encoding="unicode")
                SafeXML.fromstring(result, forbid_dtd=True)
            else:
                result = dump(updated)
                if _mapping(result, ext)[0] != updated:
                    raise Reject("changed_document_structure")
            output.write_bytes(result.encode())
        except (ValueError, TypeError, RecursionError, configparser.Error, yaml.YAMLError,
                DefusedXmlException, ElementTree.ParseError):
            raise Reject("invalid_structured_output") from None

    return Document(texts, write, removed=removed)
