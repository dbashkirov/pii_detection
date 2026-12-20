"""Translate supported OpenAI content parts to bounded local files."""
import base64
import binascii
import os
import re

import httpx

from .contracts import Reject
from .pipeline import identify, MIME

_IMAGE_TYPES = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


def inline(item, target, limit):
    value = item.get("file_data")
    if not isinstance(value, str) or not value:
        raise Reject("missing_file_data")
    mime = ""
    if value.startswith("data:"):
        header = re.match(r"data:([\w.+/-]{1,128});base64,", value)
        if not header:
            raise Reject("invalid_data_uri")
        mime = header[1]
        value = value[header.end():]
    ext = identify(item.get("filename") or "image." + _IMAGE_TYPES.get(mime, ""), mime)
    if len(value) > 4 * ((limit + 2) // 3):
        raise Reject("file_limit", 413)
    try:
        with target.open("wb") as stream:
            for start in range(0, len(value), 1 << 20):
                segment = value[start:start + (1 << 20)]
                if "=" in segment and start + len(segment) != len(value):
                    raise Reject("invalid_encoding")
                stream.write(base64.b64decode(segment, validate=True))
            if stream.tell() > limit:
                raise Reject("file_limit", 413)
    except (binascii.Error, ValueError):
        raise Reject("invalid_encoding") from None
    return target, ext


def encode(path, ext):
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return "data:" + MIME.get(ext, "text/plain") + ";base64," + encoded


def collect(data, responses):
    prompt = []
    files = []
    if responses:
        if any(data.get(k) for k in ("previous_response_id", "conversation", "background", "stream", "prompt")):
            raise Reject("unsupported_response_mode")
        for tool in data.get("tools") or []:
            if tool != {"type": "code_interpreter", "container": {"type": "auto"}}:
                raise Reject("unsupported_file_tool")
        if data.get("instructions"):
            prompt.append((data, "instructions"))
        if isinstance(data.get("input"), str):
            data["input"] = [{"role": "user", "content": data["input"]}]
    for message in data["input" if responses else "messages"]:
        if not isinstance(message, dict) or message.get("role") not in (
                "user", "assistant", "developer", "system", "tool"):
            raise Reject("unsupported_file_message")
        if responses and set(message) - {"type", "role", "content"}:
            raise Reject("unsupported_response_fields")
        content = message.get("content")
        if isinstance(content, str):
            prompt.append((message, "content"))
            continue
        if content is None and message.get("tool_calls") and not responses:
            continue
        if not isinstance(content, list):
            raise Reject("unsupported_file_content")
        for index, part in enumerate(content):
            kind = part.get("type")
            if kind == ("input_text" if responses else "text") and isinstance(part.get("text"), str):
                if set(part) - {"type", "text"}:
                    raise Reject("unsupported_text_fields")
                prompt.append((part, "text"))
                continue
            if kind == ("input_file" if responses else "file"):
                if not responses and set(part) != {"type", "file"}:
                    raise Reject("unsupported_file_fields")
                item = {k: v for k, v in part.items() if k != "type"} if responses else part.get("file")
            elif kind == ("input_image" if responses else "image_url"):
                url = part.get("image_url")
                if responses and "file_id" in part:
                    if url is not None:
                        raise Reject("invalid_file_source")
                    item = {"file_id": part["file_id"]}
                else:
                    if not responses and not isinstance(url, dict):
                        raise Reject("invalid_file_source")
                    item = {"file_data": url if responses else url.get("url")}
            else:
                raise Reject("unsupported_file_part")
            if not isinstance(item, dict):
                raise Reject("invalid_file_source")
            if "file_id" in item:
                if set(item) != {"file_id"} or not isinstance(item["file_id"], str) or not item["file_id"]:
                    raise Reject("invalid_file_source")
            elif "file_data" not in item or set(item) - {"filename", "file_data"}:
                raise Reject("invalid_file_source")
            files.append((content, index, item))
    if len(files) > 10 or (not files and not (responses and data.get("tools"))):
        raise Reject("file_count")
    return prompt, files


def delivery_text(path, ext, blocks):
    # CSV and structured adapters add field names for detection. Send the
    # reconstructed serialization so that those hints do not change the data.
    from .pipeline import FORMATS
    if FORMATS[ext] in {"delimited", "structured"}:
        raw = path.read_bytes()
        return raw.decode("utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig")
    return "\n".join(blocks)


async def retrieve(item, target, limit):
    """Only provider-returned IDs, only a deployment-controlled endpoint."""
    base, key = os.getenv("PII_FILE_PROVIDER_BASE"), os.getenv("PII_FILE_PROVIDER_KEY")
    if not base or not key:
        raise Reject("file_provider_disabled")
    fid = item.get("file_id")
    cid = item.get("container_id")
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,192}", fid or ""):
        raise Reject("invalid_provider_id")
    prefix = ""
    if cid is not None:
        from litellm.responses.utils import ResponsesAPIRequestUtils
        cid = ResponsesAPIRequestUtils.decode_container_id_to_original(cid)
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,192}", cid):
            raise Reject("invalid_container_id")
        prefix = f"/containers/{cid}"
    url = base.rstrip("/") + prefix + f"/files/{fid}/content"
    async with httpx.AsyncClient(trust_env=False, timeout=30) as client:
        async with client.stream("GET", url, headers={"Authorization": "Bearer " + key,
                                                       "Accept-Encoding": "identity"}) as res:
            if res.status_code != 200 or res.headers.get("content-encoding", "identity") != "identity":
                raise Reject("file_provider_error", 502)
            name = res.headers.get("content-disposition", "")
            match = re.search(r'filename="?([^";]+)', name)
            ext = identify(item.get("filename") or (match[1] if match else None), res.headers.get("content-type"))
            with target.open("wb") as output:
                async for chunk in res.aiter_raw():
                    if output.tell() + len(chunk) > limit:
                        raise Reject("file_limit", 413)
                    output.write(chunk)
    return target, ext
