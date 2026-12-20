"""Round trips exercise the adapters independently of NLP model quality."""
import base64
import configparser
import csv
import io
import json
import tomllib
from xml.etree import ElementTree

import pytest
import yaml
from PIL import Image

from docker.pii_documents.contracts import Policy, Reject


def load(tmp_path, module, ext, content, **settings):
    source = tmp_path / ("sample." + ext)
    source.write_bytes(content if isinstance(content, bytes) else content.encode())
    return module.read(source, ext, Policy(**settings))


def rebuild(tmp_path, doc, old="user@example.org", new="<EMAIL_1>"):
    assert any(old in block for block in doc.texts)
    path = tmp_path / "rebuilt"
    doc.write([block.replace(old, new) for block in doc.texts], path)
    return path.read_bytes()


@pytest.mark.parametrize("ext,encoding", [("py", "utf-8"), ("txt", "utf-8-sig"), ("log", "utf-16")])
def test_text_preserves_indentation_crlf_and_bom(tmp_path, ext, encoding):
    from docker.pii_documents import text
    data = '# Адрес\r\n    send("user@example.org")\r\n'
    doc = load(tmp_path, text, ext, data.encode(encoding))
    assert rebuild(tmp_path, doc).decode(encoding) == '# Адрес\r\n    send("<EMAIL_1>")\r\n'


@pytest.mark.parametrize("bad", [b"\xff\x01\x98", b"\x00A", b"PK\x03\x04", b"data:image/png;base64,abc"])
def test_binary_or_encoded_attachment_is_not_plain_text(tmp_path, bad):
    from docker.pii_documents import text
    with pytest.raises(Reject):
        load(tmp_path, text, "txt", bad)


@pytest.mark.parametrize("ext,separator", [("csv", ","), ("csv", ";"), ("tsv", "\t")])
def test_header_context_and_quoted_cells_roundtrip(tmp_path, ext, separator):
    from docker.pii_documents import delimited
    data = f'password{separator}note\r\nK8sN5dR2vQ9mX4pL{separator}"user@example.org,\n""ok"""\r\n'
    doc = load(tmp_path, delimited, ext, data)
    assert 'password: "K8sN5dR2vQ9mX4pL"' in doc.texts
    raw = rebuild(tmp_path, doc).decode()
    assert list(csv.reader(io.StringIO(raw), delimiter=separator)) == [
        ["password", "note"], ["K8sN5dR2vQ9mX4pL", '<EMAIL_1>,\n"ok"']]


@pytest.mark.parametrize("danger", ["=1+2", "   @SUM(A2)", "＋1+3"])
def test_spreadsheet_output_rejects_formula_even_after_replacement(tmp_path, danger):
    from docker.pii_documents import delimited
    doc = load(tmp_path, delimited, "csv", "id,contact\n-12,user@example.org")
    with pytest.raises(Reject):
        rebuild(tmp_path, doc, new=danger)


@pytest.mark.parametrize("ext,source", [
    ("json", r'{"config":[{"address":"user\u0040example.org","enabled":true}]}'),
    ("yaml", 'config:\n  - address: "user\\u0040example.org"\n    enabled: true'),
    ("toml", '[[config]]\naddress="user\\u0040example.org"\nenabled=true'),
])
def test_decode_strings_before_mask_and_reencode_context(tmp_path, ext, source):
    from docker.pii_documents import structured
    doc = load(tmp_path, structured, ext, source)
    raw = rebuild(tmp_path, doc, new='A "quoted" \\ value').decode()
    result = {"json": json.loads, "yaml": yaml.safe_load, "toml": tomllib.loads}[ext](raw)
    assert result == {"config": [{"address": 'A "quoted" \\ value', "enabled": True}]}


def test_xml_attributes_entities_and_mixed_text_are_checked(tmp_path):
    from docker.pii_documents import structured
    data = '<r to="user&#64;example.org">user@example.org<x/>user@example.org</r>'
    doc = load(tmp_path, structured, "xml", data)
    result = ElementTree.fromstring(rebuild(tmp_path, doc))
    assert result.get("to") == result.text == result[0].tail == "<EMAIL_1>"


def test_ini_preserves_case_and_literal_percent(tmp_path):
    from docker.pii_documents import structured
    doc = load(tmp_path, structured, "ini", "[mail]\nTo=user@example.org\nBody=50%")
    result = configparser.ConfigParser(interpolation=None)
    result.optionxform = str
    result.read_string(rebuild(tmp_path, doc).decode())
    assert dict(result["mail"]) == {"To": "<EMAIL_1>", "Body": "50%"}


@pytest.mark.parametrize("ext,source", [
    ("json", '{"a":1,"a":2}'),
    ("json", '{"a":NaN}'),
    ("json", r'{"file_data":"QUJD"}'),
    ("yaml", 'a: &x [1]\nb: *x'),
    ("yml", 'a: 1\na: 2'),
    ("yml", 'a: !!binary QUJD'),
    ("xml", '<!DOCTYPE r [<!ENTITY x "hidden">]><r>&x;</r>'),
    ("xml", '<?xml-stylesheet href="file.xsl"?><r/>'),
    ("ini", '[app]\na=1\na=2'),
    ("toml", 'a=1\na=2'),
])
def test_ambiguous_or_unchecked_structures_fail_closed(tmp_path, ext, source):
    from docker.pii_documents import structured
    with pytest.raises(Reject):
        load(tmp_path, structured, ext, source)


@pytest.mark.parametrize("original", ["user@example.org", "1234567890"])
def test_replacing_key_or_numeric_field_cannot_reveal_or_corrupt_it(tmp_path, original):
    from docker.pii_documents import structured
    doc = load(tmp_path, structured, "json", '{"user@example.org": 1234567890}')
    with pytest.raises(Reject):
        rebuild(tmp_path, doc, old=original)


def test_markdown_preserves_code_and_link_text_without_sending_url(tmp_path):
    from docker.pii_documents import markdown
    source = "# Тест\n\n[Contact][ref]\n\n[ref]: https://example.org/x\n\n~~~py\nsend('user@example.org')\n~~~"
    doc = load(tmp_path, markdown, "md", source)
    result = rebuild(tmp_path, doc).decode()
    assert "Contact" in result and "# Тест" in result and "https:" not in result
    assert "send('<EMAIL_1>')" in result
    assert doc.removed >= 1


def test_inline_image_policies_are_applied_before_ner(tmp_path):
    from docker.pii_documents import markdown
    png = io.BytesIO()
    Image.new("RGB", (4, 3)).save(png, "PNG")
    encoded = base64.b64encode(png.getvalue()).decode()
    source = f"user@example.org\n\n![photo](data:image/png;base64,{encoded})"
    with pytest.raises(Reject):
        load(tmp_path, markdown, "md", source, images="block")
    for mode in ("allow", "strip"):
        doc = load(tmp_path, markdown, "md", source, images=mode)
        assert doc.images == 1
        assert encoded not in "".join(doc.texts)
        result = rebuild(tmp_path, doc)
        assert (b"data:image/png;base64," in result) == (mode == "allow")
        assert b"<EMAIL_1>" in result


@pytest.mark.parametrize("ext,source", [
    ("rst", ".. include:: local.txt"),
    ("rst", ".. image:: photo.png"),
    ("md", "![x][url]\n\n[url]: https://example.org/photo.png"),
    ("md", "<script>hidden</script>"),
])
def test_unchecked_markup_rejected(tmp_path, ext, source):
    from docker.pii_documents import markdown
    with pytest.raises(Reject):
        load(tmp_path, markdown, ext, source)


def test_reject_oversized_expanded_context(tmp_path):
    from docker.pii_documents import delimited
    with pytest.raises(Reject) as error:
        load(tmp_path, delimited, "csv", "password,id\n" + "x,1\n" * 10, max_chars=64)
    assert error.value.status == 413


@pytest.mark.parametrize("ext,source", [
    ("json", r'{"x":"\ud800"}'),
    ("yaml", "user: !!binary U0VDUkVU"),
    ("xml", '<xml><file_data>U0VDUkVU</file_data></xml>'),
    ("json", '{"a": ["data:application/pdf;base64,QUJD"]}'),
])
def test_invalid_or_binary_scalar_is_rejected_before_analysis(tmp_path, ext, source):
    from docker.pii_documents import structured
    with pytest.raises(Reject):
        load(tmp_path, structured, ext, source)


def test_escaped_markdown_email_is_decoded_before_analysis(tmp_path):
    from docker.pii_documents import markdown
    doc = load(tmp_path, markdown, "md", "Contact: user&#64;example.org")
    assert rebuild(tmp_path, doc).strip() == b"Contact: <EMAIL_1>"


@pytest.mark.parametrize("ext,injected", [
    ("md", "![a](https://gallery.example/image.png)"),
    ("md", "<script>unsafe</script>"),
    ("rst", ".. include:: sample.txt"),
])
def test_replacements_cannot_introduce_active_markup(tmp_path, ext, injected):
    from docker.pii_documents import markdown
    doc = load(tmp_path, markdown, ext, "user@example.org")
    with pytest.raises(Reject):
        rebuild(tmp_path, doc, new=injected)


def test_optional_xml_parts_are_removed_only_under_explicit_policy(tmp_path):
    from docker.pii_documents import structured
    source = '<item href="https://outside.invalid">user@example.org</item>'
    with pytest.raises(Reject):
        load(tmp_path, structured, "xml", source)
    doc = load(tmp_path, structured, "xml", source, unsupported_content="strip")
    assert doc.removed == 1
    assert ElementTree.fromstring(rebuild(tmp_path, doc)).attrib == {}


def test_short_password_is_presented_as_a_quoted_assignment(tmp_path):
    from docker.pii_documents import structured
    doc = load(tmp_path, structured, "json", '{"password": "do not reveal"}')
    assert 'password: "do not reveal"' in doc.texts
    assert json.loads(rebuild(tmp_path, doc, old="do not reveal", new="<TOKEN_1>")) == {"password": "<TOKEN_1>"}


def test_short_password_column_retains_assignment_context_without_extra_quotes(tmp_path):
    from docker.pii_documents import delimited
    doc = load(tmp_path, delimited, "csv", 'password,name\ndo not reveal,example')
    assert 'password: "do not reveal"' in doc.texts
    result = rebuild(tmp_path, doc, old="do not reveal", new="<TOKEN_1>")
    assert result.splitlines() == [b"password,name", b"<TOKEN_1>,example"]
