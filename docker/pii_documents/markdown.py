"""Rebuild Markdown without remote targets, active HTML, or unchecked media."""
import base64
import html
import re
from pathlib import Path

import mistune
from mistune.renderers.markdown import MarkdownRenderer

from .contracts import Document, Policy, Reject
from .images import clean_image
from .text import check_text, decode


_INLINE_IMAGE = re.compile(r"data:image/(?:jpeg|png|webp);base64,([A-Za-z0-9+/=]+)", re.I)
_DIRECTIVE = re.compile(r"(?im)^[ \t]*\.\.[ \t]+(?:\|[^|\n]*\|[ \t]+)?([\w-]+)::")
_IMAGE_SLOT = "\0"  # disallowed by the text decoder


class _Renderer(MarkdownRenderer):
    def __init__(self, policy: Policy):
        super().__init__()
        self.policy = policy
        self.images = 0
        self.removed = 0
        self.encoded = []
        self.size = 0

    def __call__(self, tokens, state):
        # Reference definitions may carry destinations even if unused.
        self.removed += len(state.env["ref_links"])
        return self.render_tokens(tokens, state)

    def link(self, token, state):
        self.removed += 1
        return self.render_children(token, state)

    def text(self, token, state):
        return html.unescape(token["raw"])

    def image(self, token, state):
        self.images += 1
        if self.images > self.policy.max_elements:
            raise Reject("too_many_images", 413)
        if self.policy.images == "block":
            raise Reject("images_blocked")
        label = self.render_children(token, state)
        if self.policy.images == "strip":
            self.removed += 1
            return label
        # Never dereference a caller-provided URL or file path.
        match = _INLINE_IMAGE.fullmatch(token["attrs"]["url"])
        if not match:
            raise Reject("external_image")
        try:
            clean = clean_image(base64.b64decode(match[1], validate=True), self.policy)
        except ValueError:
            raise Reject("invalid_image") from None
        self.size += len(clean)
        if self.size > self.policy.max_bytes:
            raise Reject("document_too_large", 413)
        self.encoded.append(base64.b64encode(clean).decode("ascii"))
        return "![" + label + "](" + _IMAGE_SLOT + ")"

    def inline_html(self, token, state):
        if self.policy.unsupported_content != "strip":
            raise Reject("raw_html")
        self.removed += 1
        return ""

    block_html = inline_html


def _validate_markup(data, expected):
    # The replacement itself could create a second image or raw HTML tag.
    targets = []
    stack = list(reversed(mistune.create_markdown(renderer="ast")(data)))
    while stack:
        token = stack.pop()
        if token["type"] in ("inline_html", "block_html"):
            raise Reject("raw_html")
        if token["type"] == "image":
            targets.append(token["attrs"]["url"])
        stack.extend(reversed(token.get("children", ())))
    if targets != expected:
        raise Reject("image_mismatch")


def read(source: Path, ext: str, policy: Policy) -> Document:
    data, _, _ = decode(source, policy)
    renderer = _Renderer(policy)
    if ext == "rst":
        # Only inert reStructuredText; never execute directives or fetch includes.
        if _DIRECTIVE.search(data):
            raise Reject("rst_directive")
    else:
        data = mistune.create_markdown(renderer=renderer)(data)
    texts = data.split(_IMAGE_SLOT)
    for block in texts:
        check_text(block)

    def write(values: list[str], output: Path):
        parts = []
        targets = ["data:image/png;base64," + item for item in renderer.encoded]
        for i, block in enumerate(values):
            check_text(block)
            if i:
                parts.append(targets[i - 1])
            parts.append(block)
        result = "".join(parts)
        if ext == "rst":
            if _DIRECTIVE.search(result):
                raise Reject("rst_directive")
        else:
            _validate_markup(result, targets)
        output.write_bytes(result.encode())

    return Document(texts, write, renderer.images, renderer.removed)
