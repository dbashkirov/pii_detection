"""WebUI task transport. Only the rendered, guarded prompt goes to inference."""
import hmac
import json
import re

PREFIX = "pii-webui-task/v1\n"
WIRE_HEADER = re.compile(re.escape(PREFIX) + r"[0-9a-f]{64}\n")
_FIELDS = re.compile(r"{{(messages|prompt|responses)(?::(start|end|middletruncate):(\d+))?"
                     r"(?:\|(start|end|middletruncate):(\d+))?}}", re.I)


def _signature(secret, payload):
    if not secret:
        raise ValueError("Missing WebUI task signing key")
    key = hmac.digest(secret.encode(), b"pii/webui-task/v1", "sha256")
    return hmac.digest(key, payload.encode(), "sha256").hex()


def encode_task(secret, owner, chat, model, messages, template, prompt=None, responses=()):
    body = json.dumps(dict(owner=owner, chat=chat, model=model, messages=messages, template=template,
                           prompt=prompt, responses=responses),
                      ensure_ascii=False, separators=(",", ":"))
    return PREFIX + _signature(secret, body) + "\n" + body


def decode_task(wire, secret, owner, chat):
    if not WIRE_HEADER.match(wire):
        raise ValueError("Invalid WebUI task header")
    signature, separator, body = wire[len(PREFIX):].partition("\n")
    if not separator or not hmac.compare_digest(signature, _signature(secret, body)):
        raise ValueError("Invalid WebUI task signature")
    task = json.loads(body)
    if (owner and task["owner"] != owner) or (chat and task["chat"] != chat):
        raise ValueError("WebUI task scope mismatch")
    return task


def _window(value, mode, count, joiner, extra_at_start=False):
    if not mode or int(count) >= len(value):
        return value
    n = int(count)
    if n == 0:
        return value[:0]
    if mode.lower() == "start":
        return value[:n]
    if mode.lower() == "end":
        return value[-n:]
    first = (n + int(extra_at_start)) // 2
    last = n - first
    return value[:first] + joiner + (value[-last:] if last else value[:0])


def render_task(template, messages, prompt=None, responses=()):
    # A message containing braces must never expand another message.
    def field(match):
        source, mode, count, filter_mode, limit = match.groups()
        if source.lower() == "prompt":
            value = prompt if prompt is not None else next(
                (m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            return _window(value, mode, count, "...", extra_at_start=True)
        if source.lower() == "responses":
            return "\n\n".join('"""' + answer + '"""' for answer in responses)
        selected = _window(messages, mode, count, [])
        return "\n".join(m["role"].upper() + ": " + _window(m["content"], filter_mode, limit, "...")
                         for m in selected)
    return _FIELDS.sub(field, template)
