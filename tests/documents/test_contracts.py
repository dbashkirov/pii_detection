import pytest
from docker.pii_documents.contracts import Document, Policy, Reject


def test_rebuild_requires_one_replacement_per_block(tmp_path):
    doc = Document(["abc", "def"], lambda values, path: path.write_text("".join(values)))
    with pytest.raises(Reject):
        doc.rebuild(["abc"], tmp_path / "out.txt")
    assert not (tmp_path / "out.txt").exists()


@pytest.mark.parametrize("opts", [{"images": "passthrough"}, {"unsupported_content": "allow"}, {"max_bytes": 0}])
def test_invalid_policy_rejected_at_startup(opts):
    with pytest.raises(ValueError):
        Policy(**opts)
