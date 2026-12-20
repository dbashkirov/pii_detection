import io

import pytest
from PIL import Image, PngImagePlugin

from docker.pii_documents import images
from docker.pii_documents.contracts import Policy, Reject


def picture(fmt="PNG"):
    buffer = io.BytesIO()
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("author", "private@example.org")
    exif = Image.Exif()
    exif[315] = "private@example.org"
    Image.new("RGB", (18, 19), "red").save(buffer, fmt, exif=exif, pnginfo=metadata)
    return buffer.getvalue()


@pytest.mark.parametrize(("ext", "fmt"), [
    ("png", "PNG"), ("jpg", "JPEG"), ("jpeg", "JPEG"), ("webp", "WEBP")
])
def test_standalone_allow_regenerates_only_pixels_in_same_format(tmp_path, ext, fmt):
    source = tmp_path / ("image." + ext)
    source.write_bytes(picture(fmt) + b"private trailer")
    document = images.read(source, ext, Policy(images="allow"))
    assert document.texts == [] and document.images == 1
    result = tmp_path / "output"
    document.write([], result)
    assert b"private" not in result.read_bytes()
    with Image.open(result) as restored:
        assert restored.format == fmt and restored.size == (18, 19)
        assert restored.getpixel((1, 1))[0] > 240 and not restored.getexif()


@pytest.mark.parametrize("policy", ["block", "strip"])
def test_standalone_images_cannot_be_stripped_to_empty_files(tmp_path, policy):
    path = tmp_path / "image.png"
    path.write_bytes(picture())
    with pytest.raises(Reject):
        images.read(path, "png", Policy(images=policy))


def test_embedded_images_use_same_policy():
    raw = picture("JPEG")
    with pytest.raises(Reject):
        images.clean_image(raw, Policy())
    assert images.clean_image(raw, Policy(images="strip")) is None
    cleaned = images.clean_image(raw, Policy(images="allow"))
    assert cleaned.startswith(b"\x89PNG") and b"private" not in cleaned


def test_allow_only_applies_to_supported_raster_files(tmp_path):
    allow = Policy(images="allow")
    path = tmp_path / "fake.jpg"
    path.write_bytes(picture())
    with pytest.raises(Reject):
        images.read(path, "jpg", allow)
    animated = io.BytesIO()
    frame = Image.new("RGB", (10, 10), "green")
    frame.save(animated, "PNG", save_all=True, append_images=[Image.new("RGB", (10, 10), "red")])
    for data in (animated.getvalue(), b"broken", picture("PNG")[:36], picture("GIF")):
        with pytest.raises(Reject):
            images.clean_image(data, allow)
    with pytest.raises(Reject) as error:
        images.clean_image(picture(), Policy(images="allow", max_expanded_bytes=100))
    assert error.value.status == 413
