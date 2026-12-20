import base64

import pytest

from docker.pii_documents.contracts import Reject
from docker.pii_documents.transport import collect, inline, encode


@pytest.mark.parametrize("item,limit,code", [
    ({"filename":"x.txt", "file_data":"QUJD"}, 2, 413),
    ({"filename":"x.txt", "file_data":"YQ==Yg=="}, 10, 400),
    ({"filename":"x.png", "file_data":"data:text/plain;base64,YQ=="}, 10, 415),
    ({"filename":"x.txt", "file_data":"https://example.org/a"}, 100, 400),
])
def test_decode_limit_and_identity(tmp_path, item, limit, code):
    with pytest.raises(Reject) as e:
        inline(item, tmp_path / "source", limit)
    assert e.value.status == code


def test_base64_roundtrip_across_io_boundary(tmp_path):
    raw = b"abc" * 300000
    item = {"filename":"a.txt", "file_data":base64.b64encode(raw).decode()}
    path, ext = inline(item, tmp_path / "source", len(raw))
    assert encode(path, ext) == "data:text/plain;base64," + item["file_data"]


def test_image_by_id_requires_single_source():
    item = {"type":"input_image", "file_id":"file-test"}
    request = {"input":[{"role":"user", "content":[item]}]}
    _, files = collect(request, True)
    assert files[0][-1] == {"file_id":"file-test"}
    item["image_url"] = "remote"
    with pytest.raises(Reject):
        collect(request, True)


@pytest.mark.parametrize("extra", [
    {"previous_response_id":"r"}, {"conversation":"c"}, {"stream":True}, {"background":True},
    {"tools":[{"type":"code_interpreter","container":{"type":"auto","file_ids":["file-old"]}}]},
    {"tools":[{"type":"file_search"}]},
])
def test_opaque_provider_side_file_context_rejected(extra):
    with pytest.raises(Reject):
        collect({"input":[{"role":"user","content":[{"type":"input_file","file_id":"file-ok"}]}],
                 **extra}, True)


@pytest.mark.parametrize("item", [
    {"file_id":"file-x", "file_data":"AA=="}, {"url":"https://example.org/"},
    {"file_id":None}, {"file_data":"AA==", "source":"untrusted"},
])
def test_single_unambiguous_source(item):
    with pytest.raises(Reject):
        collect({"messages":[{"role":"user","content":[{"type":"file","file":item}]}]}, False)
