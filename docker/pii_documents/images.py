"""Images are either denied, dropped, or explicitly allowed without OCR."""
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

from .contracts import Document, Policy, Reject


_FORMATS = {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "webp": "WEBP"}


def _encode(source, output, policy, expected=None):
    # Never carry EXIF, comments, profiles, thumbnails or trailing data across.
    # Restrict Pillow's decoder selection before attempting to open untrusted input.
    try:
        with Image.open(source, formats=("JPEG", "PNG", "WEBP")) as img:
            if expected and img.format != expected:
                raise Reject("image_format_mismatch")
            if img.width * img.height * 4 > policy.max_expanded_bytes:
                raise Reject("image_too_large", 413)
            if getattr(img, "n_frames", 1) != 1:
                raise Reject("animated_image")
            mode = "RGBA" if img.has_transparency_data else "RGB"
            clean = ImageOps.exif_transpose(img).convert(mode)
            clean.info.clear()
            clean.save(output, expected or "PNG")
    except Image.DecompressionBombError:
        raise Reject("image_too_large", 413) from None
    except (OSError, ValueError, SyntaxError):
        raise Reject("invalid_image") from None


def clean_image(raw: bytes, policy: Policy) -> bytes | None:
    if policy.images == "strip":
        return None
    if policy.images != "allow":
        raise Reject("images_blocked")
    output = BytesIO()
    _encode(BytesIO(raw), output, policy)
    return output.getvalue()


def read(source: Path, ext: str, policy: Policy) -> Document:
    if policy.images != "allow":
        raise Reject("images_blocked")
    output = BytesIO()
    _encode(source, output, policy, _FORMATS[ext])
    return Document([], lambda _, path: path.write_bytes(output.getvalue()), images=1)
