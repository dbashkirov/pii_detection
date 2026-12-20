"""Reuse completed PII checks while binding numbered labels to the current request."""
import asyncio
import hashlib
import io
import json
import os
import re
import secrets
import sys
import time
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

import aiohttp
from attr import evolve
from fastapi import HTTPException

from dialog_tasks import WIRE_HEADER, decode_task, render_task
from dialog_cache import process_cache
from pii_documents.gateway import FileGateway, has_files, checked_stream
from pii_documents.routes import install
from dialog_names import NameBook, UnparsedLabel, local_governor, bank_words, contains_bound_marker, known_spans, replacements, scope_seed
from litellm.types.utils import Delta, ModelResponse, ModelResponseStream
from litellm.exceptions import GuardrailRaisedException
from litellm.proxy.guardrails.guardrail_hooks.presidio import (
    OPTIONAL_PresidioPIIMasking,
    _analyze_items,
    _resolve_overlapping_spans,
)


_recording = ContextVar("presidio_recording", default=None)


@dataclass
class _InputWork:
    remaining: int
    arguments: list = field(default_factory=list)


_input_work = ContextVar("pii_input_work", default=None)
_SERVICE_UNAVAILABLE = "Сервис проверки персональных данных недоступен"
_SERVICE_ERRORS = {
    "busy": "Сервис проверки персональных данных занят. Повторите запрос позже.",
    "queue_timeout": "Истекло время ожидания в очереди на проверку персональных данных.",
    "not_ready": "Сервис проверки персональных данных запускается. Повторите запрос позже.",
}
_MARKER_HINT = ("Если упоминаешь данные, заменённые меткой в угловых скобках, "
                "скопируй метку целиком со скобками, сохрани её буквы, цифры и знаки.")


def _with_marker_hint(messages):
    first = messages[0]
    if first.get("role") in ("system", "developer"):
        content = first.get("content")
        if isinstance(content, str):
            if content.endswith(_MARKER_HINT):
                return messages
            return [dict(first, content=content + "\n\n" + _MARKER_HINT), *messages[1:]]
        if isinstance(content, list):
            part = {"type": "text", "text": _MARKER_HINT}
            if part in content:
                return messages
            return [dict(first, content=[*content, part]), *messages[1:]]
    return [{"role": "system", "content": _MARKER_HINT}, *messages]


def _unique_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate tool argument key")
    return fields


def _same_argument_shape(before, after):
    if type(before) is not type(after):
        return False
    if isinstance(before, dict):
        return before.keys() == after.keys() and all(_same_argument_shape(v, after[k]) for k, v in before.items())
    if isinstance(before, list):
        return len(before) == len(after) and all(_same_argument_shape(a, b) for a, b in zip(before, after))
    return isinstance(before, str) or before == after


def _next_parent(parent, role, revision):
    if parent is not None and revision is not None:
        return hashlib.blake2s(parent + role.encode() + revision.to_bytes(8, "big"), digest_size=16).digest()
    return None


def _plain_roles(inputs, data):
    messages = data.get("messages")
    scoped = inputs.get("structured_messages")
    texts = inputs.get("texts", [])
    if (not messages or not scoped or len(messages) != len(scoped) or len(messages) != len(texts)
            or data.get("tools") or data.get("functions") or data.get("metadata", {}).get("pii_tokens")):
        return None
    roles = []
    for msg, selected, text in zip(messages, scoped, texts):
        if (selected is not msg or set(msg) != {"role", "content"}
                or msg["role"] not in ("system", "assistant", "user")
                or msg["content"] != text):
            return None
        roles.append(msg["role"])
    return roles


def _complete_reply(data, raw):
    choices = getattr(data.get("response"), "choices", ())
    return (not data.get("stream") and len(choices) == 1
            and choices[0].finish_reason in ("stop", "length")
            and getattr(choices[0].message, "content", None) == raw)


class _StreamText:
    """Keep only a small, single-choice text reply with an observed terminal chunk."""

    def __init__(self, limit):
        self.limit = limit
        self.buffer = io.StringIO()
        self.finished = False

    def observe(self, chunk):
        if self.buffer is None:
            return
        if not hasattr(chunk, "choices"):
            self.buffer = None
            return
        choices = getattr(chunk, "choices", ())
        if not choices:  # final usage chunk
            return
        choice = choices[0]
        delta = getattr(choice, "delta", None)
        text = getattr(delta, "content", None) or ""
        if (len(choices) != 1 or choice.index != 0 or delta is None
                or not isinstance(text, str) or getattr(delta, "tool_calls", None)
                or self.buffer.tell() + len(text) > self.limit):
            self.buffer = None
            return
        if self.finished:
            # LiteLLM may emit usage as a final empty choice after the stop chunk.
            if text or choice.finish_reason is not None:
                self.buffer = None
            return
        self.buffer.write(text)
        self.finished = choice.finish_reason in ("stop", "length")


def _remember_reply(cache, receipt, raw, shown, tokens):
    # Verify the exact text that the upstream unmasker delivered. Its fallback
    # for a truncated label, for example, cannot prove this simple alignment.
    if sys.getsizeof(shown) > cache.limit:
        return
    spans = []
    bindings = {}
    last = offset = 0
    for start, stop, kind, original in replacements(raw, tokens):
        literal = raw[last:start]
        if not shown.startswith(literal, offset):
            return
        offset += len(literal)
        if not shown.startswith(original, offset):
            return
        spans.append((kind, offset, offset + len(original)))
        _add_binding(bindings, raw[start:stop], *spans[-1])
        offset += len(original)
        last = stop
    if len(shown) - offset == len(raw) - last and shown.startswith(raw[last:], offset):
        namespace, parent = receipt
        key = cache.key(namespace, shown, parent)
        old = cache.get(key)
        plan = tuple(spans)
        if old is not None and (old.ambiguous or old.spans != plan
                                or (plan and old.rendered != raw)):
            old.ambiguous = True
            return
        entry = cache.put(key, plan, raw if spans else None, tuple(bindings.values()))
        if entry is not None:
            entry.receipt = True
        if entry is not None and entry.bank_mask is None and getattr(tokens, "names", None):
            entry.bank_mask = bank_words(shown)
        return entry


def _add_binding(bindings, label, kind, start, stop):
    if label in bindings:
        kind, start, stop, _, count = bindings[label]
    else:
        count = 0
    bindings[label] = (kind, start, stop, label, count + 1)


def _namespace(guard, data):
    headers = (data.get("proxy_server_request") or {}).get("headers") or {}
    principal = (data.get("metadata") or {}).get("user_api_key")
    owner = headers.get("x-openwebui-user-id")
    chat = headers.get("x-openwebui-chat-id")
    if not all(isinstance(s, str) and 0 < len(s) <= 256 for s in (principal, owner, chat)):
        return None
    if (not guard.output_parse_pii or guard.mock_redacted_text is not None
            or guard.ad_hoc_recognizers or guard.get_guardrail_dynamic_request_body_params(data)):
        return None
    profile = (principal, owner, chat, data.get("model"), guard.guardrail_name,
               guard.presidio_analyzer_api_base, guard.presidio_anonymizer_api_base,
               guard.presidio_language, guard.presidio_analyze_chunk_size_bytes,
               guard.pii_entities_config, guard.presidio_score_thresholds,
               guard.presidio_entities_deny_list)
    return hashlib.sha256(json.dumps(profile, sort_keys=True).encode()).digest()


class _NumberedTokens(dict):
    """LiteLLM's label-to-original map, with a request-local index for masking."""

    def __init__(self, existing, seed, registry_path=None):
        super().__init__(existing)
        self.by_value = {
            (label[1:].rsplit("_", 1)[0], original): label
            for label, original in self.items()
        }
        self.next_number = len(self) + 1
        self.has_technical_marker = False
        self.names = NameBook(seed, registry_path) if os.getenv("PII_NAME_PSEUDONYMS", "1") != "0" else None

    def __bool__(self):
        return len(self) > 0 or bool(self.names and self.names.reverse)

    def label_for(self, kind, value, hint=None, governor=None):
        if kind == "NAME" and self.names is not None:
            alias = self.names.mask(value, hint, governor)
            if alias is not None:
                self.has_technical_marker |= "<" in alias
                return alias
        self.has_technical_marker = True
        key = (kind, value)
        label = self.by_value.get(key)
        if label is None:
            while True:
                label = f"<{kind}_{self.next_number}>"
                self.next_number += 1
                if label not in self and (self.names is None or label not in self.names.literal_labels):
                    break
            self[label] = value
            self.by_value[key] = label
        if kind == "NAME" and self.names is not None and value in self.names.unparsed:
            return UnparsedLabel(label)
        return label


def _restore(text, tokens, final=False):
    parts = []
    end = 0
    for start, stop, _, original in replacements(text, tokens):
        parts.extend((text[end:start], original))
        end = stop
    tail = text[end:]
    if final and (bracket := tail.rfind("<")) >= 0 and ">" not in tail[bracket:]:
        partial = tail[bracket:]
        matches = {value for key, value in tokens.items()
                   if len(partial) >= min(20, len(key) // 2) and key.startswith(partial)}
        if len(matches) == 1:
            tail = tail[:bracket] + matches.pop()
    return "".join(parts) + tail if parts else tail


# Separators end identifiers immediately. Angle brackets delimit issued markers
# even when the provider emits a marker directly next to a word.
_STREAM_PART = re.compile(r"[\w\\-]+|[<>]|[^\w\\<>-]+")


class _ReplyTail:
    def __init__(self, limit):
        self.limit = limit
        self.pending = ""
        self.long_word = False

    def feed(self, text, tokens, final=False):
        out = []
        for match in _STREAM_PART.finditer(text):
            value = match[0]
            char = value[0]
            if char.isalnum() or char in "_\\-":
                if self.long_word:
                    out.append(value)
                elif len(self.pending) + len(value) > self.limit:
                    out.extend((self.pending, value))
                    self.pending = ""
                    self.long_word = True
                else:
                    self.pending += value
                continue
            if char == ">" and self.pending.startswith("<"):
                out.append(_restore(self.pending + ">", tokens))
                self.pending = ""
            else:
                if self.pending:
                    out.append(_restore(self.pending, tokens))
                self.pending = "<" if char == "<" else ""
                if char != "<":
                    out.append(value)
            self.long_word = False
        if final and self.pending:
            out.append(_restore(self.pending, tokens, final=True))
            self.pending = ""
        return "".join(out)


_JSON_OUTSIDE = re.compile(r'[^"{}\[\],:]+|.')
_JSON_STRING = re.compile(r'[^"\\]+')
_SURROGATE = re.compile(r'[\ud800-\udfff]')


class _ToolArguments:
    """Restore JSON string values across deltas, leaving keys and structure intact."""

    def __init__(self, limit):
        self.limit = limit
        self.containers = []
        self.key = False
        self.in_string = False
        self.value = None
        self.escape = ""

    def _emit(self, text, tokens, final=False):
        # Escape after restoration: an original value can contain a quote or newline.
        value = self.value.feed(text, tokens, final=final)
        encoded = json.dumps(value, ensure_ascii=False)[1:-1]
        return _SURROGATE.sub(lambda m: f"\\u{ord(m[0]):04x}", encoded)

    def feed(self, text, tokens, final=False):
        text = self.escape + text
        self.escape = ""
        out = []
        pos = 0
        while pos < len(text):
            char = text[pos]
            if not self.in_string:
                token = _JSON_OUTSIDE.match(text, pos)[0]
                out.append(token)
                pos += len(token)
                if token == '"':
                    self.in_string = True
                    self.value = None if self.key else _ReplyTail(self.limit)
                elif token in ("{", "["):
                    self.containers.append(token)
                    self.key = token == "{"
                elif token in ("}", "]") and self.containers:
                    self.containers.pop()
                elif token in (":", ","):
                    self.key = token == "," and self.containers[-1:] == ["{"]
            elif char == '"':
                if self.value is not None:
                    out.append(self._emit("", tokens, final=True))
                self.value = None
                self.in_string = False
                out.append(char)
                pos += 1
            elif char == "\\":
                size = 6 if text[pos + 1:pos + 2] == "u" else 2
                raw = text[pos:pos + size]
                if len(raw) < size:
                    self.escape = raw
                    break
                if self.value is None:
                    out.append(raw)
                else:
                    try:
                        decoded = json.loads('"' + raw + '"')
                    except ValueError:
                        out.extend((self._emit("", tokens, final=True), raw))
                    else:
                        out.append(self._emit(decoded, tokens))
                pos += size
            else:
                literal = _JSON_STRING.match(text, pos)[0]
                out.append(literal if self.value is None else self._emit(literal, tokens))
                pos += len(literal)
        if final:
            if self.value is not None:
                out.append(self._emit("", tokens, final=True))
            out.append(self.escape)
            self.escape = ""
        return "".join(out)


class _ChoiceReply:
    """Independent tails for the fields and parallel calls of a single choice."""

    def __init__(self, limit):
        self.limit = limit
        self.fields = {}
        self.calls = {}

    def restore(self, delta, tokens, final):
        updates = {}
        for field in ("content", "reasoning_content"):
            part = getattr(delta, field, None)
            if isinstance(part, str) or (final and field in self.fields):
                if field not in self.fields:
                    self.fields[field] = _ReplyTail(self.limit)
                value = self.fields[field].feed(part or "", tokens, final=final)
                if part is not None or value:
                    updates[field] = value
        calls = []
        for call in delta.tool_calls or ():
            fn = call.function
            if fn is not None and isinstance(fn.arguments, str):
                if call.index not in self.calls:
                    self.calls[call.index] = _ToolArguments(self.limit)
                value = self.calls[call.index].feed(fn.arguments, tokens)
                call = call.model_copy(update={"function": fn.model_copy(update={"arguments": value})})
            calls.append(call)
        if final:
            for index, stream in self.calls.items():
                rest = stream.feed("", tokens, final=True)
                if rest:
                    calls.extend(Delta(tool_calls=[dict(index=index, function={"arguments": rest})]).tool_calls)
        if calls:
            updates["tool_calls"] = calls
        return delta.model_copy(update=updates) if updates else delta


class _PresidioConnection:
    def __init__(self, session):
        self.session = session

    def post(self, url, **kwargs):
        timeout = kwargs.get("timeout", self.session.timeout)
        kwargs["timeout"] = evolve(timeout, connect=min(timeout.connect or 2.0, 2.0))
        return self.session.post(url, raise_for_status=self._service_status, **kwargs)

    @staticmethod
    async def _service_status(response):
        if response.status == 413 or response.status >= 500:
            response.release()
            response.raise_for_status()


class DialogPresidio(OPTIONAL_PresidioPIIMasking):
    def __init__(self, *args, pii_unsupported_call_types="block", **kwargs):
        if pii_unsupported_call_types not in ("block", "allow"):
            raise ValueError("pii_unsupported_call_types must be 'block' or 'allow'")
        self.pii_unsupported_call_types = pii_unsupported_call_types
        super().__init__(*args, **kwargs)
        self.files = FileGateway(self)
        proxy = sys.modules.get("litellm.proxy.proxy_server")
        if getattr(proxy, "app", None) is not None:
            install(proxy.app, self.files)

    # The generic dispatcher skips our route check on unmapped calls, even
    # when only input masking is enabled. Response settings must not select it.
    use_native_lifecycle_hooks = True

    async def async_pre_call_hook(self, user_api_key_dict, cache, data, call_type):
        from litellm.proxy.utils import unified_guardrail
        # LiteLLM returns unmapped requests unchanged. Admit only routes we protect.
        documents = has_files(data)
        responses = call_type in ("responses", "aresponses")
        if call_type not in ("completion", "acompletion") and not (responses and documents):
            if self.pii_unsupported_call_types == "allow":
                return data
            raise HTTPException(400, "PII gateway supports Chat Completions for text inference")
        if not documents:
            data["guardrail_to_apply"] = self
        work = _InputWork(int(os.getenv("PII_MAX_NEW_CHARS", "2000000")))
        context = _input_work.set(work)
        try:
            async with asyncio.timeout(float(os.getenv("PII_INPUT_TIMEOUT_SECONDS", "120"))):
                if documents:
                    result = await self.files.request(data, user_api_key_dict, responses)
                else:
                    work.arguments = self._tool_arguments(data.get("messages") or ())
                    result = await unified_guardrail.async_pre_call_hook(user_api_key_dict, cache, data, call_type)
                if work.arguments and isinstance(result, dict):
                    # The stock translator may skip a legacy function-only message.
                    await self._dialog_with_arguments({"texts": []}, result, work.arguments, None)
        except TimeoutError:
            raise HTTPException(504, "PII input processing timed out") from None
        finally:
            _input_work.reset(context)
        if isinstance(result, dict) and result.get("messages"):
            tokens = (result.get("metadata") or {}).get("pii_tokens")
            if isinstance(tokens, _NumberedTokens) and tokens.has_technical_marker:
                result["messages"] = _with_marker_hint(result["messages"])
        elif responses and documents:
            tokens = (result.get("metadata") or {}).get("pii_tokens")
            instructions = result.get("instructions") or ""
            if isinstance(tokens, _NumberedTokens) and tokens.has_technical_marker and not instructions.endswith(_MARKER_HINT):
                result["instructions"] = (instructions + "\n\n" + _MARKER_HINT).lstrip()
        return result

    def _tool_arguments(self, messages):
        pending = []
        for message in messages:
            for fn in [message.get("function_call"), *(
                    call.get("function") for call in message.get("tool_calls") or ())]:
                if not fn or "arguments" not in fn:
                    continue
                try:
                    raw = fn["arguments"]
                    if not isinstance(raw, str):
                        raise ValueError
                    if self.presidio_analyze_chunk_size_bytes and len(raw) > self.presidio_analyze_chunk_size_bytes:
                        raise HTTPException(413, "Tool arguments exceed the PII transport limit")
                    arguments = json.loads(raw, object_pairs_hook=_unique_fields)
                    if not isinstance(arguments, dict):
                        raise ValueError
                    # Check decoded Unicode and field labels together.
                    pending.append((fn, json.dumps(arguments, ensure_ascii=False, allow_nan=False)))
                except (ValueError, TypeError, RecursionError):
                    raise HTTPException(400, "Invalid JSON object in tool arguments") from None
        return pending

    async def _dialog_with_arguments(self, inputs, data, pending, logging_obj):
        texts = inputs.get("texts", [])
        count = len(texts)
        together = dict(inputs, texts=[*texts, *(raw for _, raw in pending)])
        protected = await self._dialog_input(together, data, logging_obj)
        for (fn, raw), value in zip(pending, protected["texts"][count:], strict=True):
            if value != raw:
                try:
                    if not _same_argument_shape(json.loads(raw), json.loads(value, object_pairs_hook=_unique_fields)):
                        raise ValueError
                except (ValueError, RecursionError):
                    raise HTTPException(400, "Cannot safely mask structured tool arguments") from None
            fn["arguments"] = value
        pending.clear()
        inputs["texts"] = protected["texts"][:count]
        return inputs

    async def async_moderation_hook(self, data, user_api_key_dict, call_type):
        from litellm.proxy.utils import unified_guardrail
        data["guardrail_to_apply"] = self
        return await unified_guardrail.async_moderation_hook(data, user_api_key_dict, call_type)

    @asynccontextmanager
    async def _get_session_iterator(self):
        async with super()._get_session_iterator() as session:
            yield _PresidioConnection(session)

    async def analyze_text(self, text, presidio_config, request_data):
        # Both prompts and extracted files reach this point on cache misses.
        work = _input_work.get()
        if work is not None:
            work.remaining -= len(text)
            if work.remaining < 0:
                raise HTTPException(413, "PII input exceeds the per-request analysis budget")
        return await super().analyze_text(text=text, presidio_config=presidio_config, request_data=request_data)

    async def check_pii(self, text, *args, **kwargs):
        try:
            return await super().check_pii(text, *args, **kwargs)
        except Exception as exc:
            # Presidio wraps transport failures; keep remote diagnostics out of chat.
            cause = exc
            while cause is not None:
                if isinstance(cause, aiohttp.ClientResponseError):
                    if cause.status == 413:
                        raise HTTPException(413, "Документ слишком велик для проверки персональных данных") from None
                    if cause.status == 504:
                        raise HTTPException(504, "Истекло время проверки персональных данных") from None
                    if cause.status >= 500:
                        reason = (cause.headers or {}).get("X-PII-Error") if cause.status == 503 else None
                        raise HTTPException(503, _SERVICE_ERRORS.get(reason, _SERVICE_UNAVAILABLE)) from None
                if isinstance(cause, (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)):
                    raise HTTPException(503, _SERVICE_UNAVAILABLE) from None
                if isinstance(cause, TimeoutError):
                    raise HTTPException(504, "Истекло время проверки персональных данных") from None
                cause = cause.__cause__
            raise

    async def async_post_call_success_hook(self, data, user_api_key_dict, response):
        await self.files.reply(data, user_api_key_dict, response)
        if self.apply_to_output:
            return await super().async_post_call_success_hook(data, user_api_key_dict, response)
        if not isinstance(response, ModelResponse):
            # Preserve endpoint-specific translation for non-Chat-Completions APIs.
            from litellm.proxy.utils import unified_guardrail
            return await unified_guardrail.async_post_call_success_hook(
                dict(data, guardrail_to_apply=self), user_api_key_dict, response)
        tokens = (data.get("metadata") or {}).get("pii_tokens")
        limit = max(260, max(map(len, tokens), default=0)) if tokens else 260
        for choice in response.choices:
            message = getattr(choice, "message", None)
            if message is None:
                continue
            raw = message.content
            if tokens:
                if isinstance(raw, str):
                    message.content = self._unmask_pii_text(raw, tokens)
                elif isinstance(raw, list):
                    for item in raw:
                        if isinstance(item, dict) and isinstance(item.get("text"), str):
                            item["text"] = self._unmask_pii_text(item["text"], tokens)
                reasoning = getattr(message, "reasoning_content", None)
                if isinstance(reasoning, str):
                    message.reasoning_content = self._unmask_pii_text(reasoning, tokens)
                for call in message.tool_calls or ():
                    fn = call.function
                    if fn is not None and isinstance(fn.arguments, str):
                        fn.arguments = _ToolArguments(limit).feed(fn.arguments, tokens, final=True)
            receipt = getattr(tokens, "reply_parent", None)
            if (receipt and isinstance(raw, str) and len(response.choices) == 1
                    and choice.finish_reason in ("stop", "length") and not message.tool_calls):
                cache = process_cache()
                if cache is not None:
                    _remember_reply(cache, receipt, raw, message.content, tokens)
        return response

    @staticmethod
    def _unmask_pii_text(text, pii_tokens):
        return _restore(text, pii_tokens, final=True)

    async def _stream_pii_unmasking(self, response, request_data):
        tokens = request_data["metadata"]["pii_tokens"]
        limit = max(260, max(map(len, tokens), default=0))
        tails = {}
        last = None
        async for chunk in response:
            if not isinstance(chunk, ModelResponseStream):
                if isinstance(chunk, bytes):
                    chunk = self._unmask_sse_bytes_chunk(chunk, tokens)
                elif getattr(chunk, "type", None) in ("response.completed", "response.incomplete"):
                    self._unmask_responses_api_completed_chunk(chunk, tokens)
                yield chunk
                continue
            choices = []
            for choice in chunk.choices:
                if choice.index not in tails:
                    tails[choice.index] = _ChoiceReply(limit)
                final = choice.finish_reason is not None
                delta = tails[choice.index].restore(choice.delta, tokens, final)
                if final:
                    tails.pop(choice.index)
                if delta is not choice.delta:
                    choice = choice.model_copy(update={"delta": delta})
                choices.append(choice)
            last = chunk
            yield chunk.model_copy(update={"choices": choices})
        # A provider may close cleanly without a terminal event. Deliver the
        # remaining text but do not manufacture a finish reason or a receipt.
        for index, tail in tails.items():
            delta = tail.restore(Delta(), tokens, final=True)
            if delta.content or getattr(delta, "reasoning_content", None) or delta.tool_calls:
                yield ModelResponseStream(id=last.id, model=last.model, created=last.created,
                                          choices=[dict(index=index, finish_reason=None, delta=delta)])

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
        from litellm.proxy.utils import ProxyLogging, unified_guardrail
        response = checked_stream(response)
        # Native Chat Completions use our field-aware iterator. Retain the proxy's
        # provider-specific stream translation on endpoints such as /v1/messages.
        if (user_api_key_dict is not None and not self.mask_response_content
                and ProxyLogging._stream_requires_guardrail_translation(user_api_key_dict)):
            async for chunk in unified_guardrail.async_post_call_streaming_iterator_hook(
                    user_api_key_dict, response, request_data, guardrail_to_apply=self,
                    buffer_until_moderated_default=True):
                yield chunk
            return
        tokens = (request_data.get("metadata") or {}).get("pii_tokens")
        receipt = getattr(tokens, "reply_parent", None)
        cache = process_cache() if receipt else None
        if cache is None:
            async for chunk in super().async_post_call_streaming_iterator_hook(user_api_key_dict, response, request_data):
                yield chunk
            return

        limit = min(65536, cache.limit // 8)
        raw, shown = _StreamText(limit), _StreamText(limit)

        async def observed():
            async for chunk in response:
                raw.observe(chunk)
                yield chunk

        published = None
        terminal_seen = False
        async for chunk in super().async_post_call_streaming_iterator_hook(user_api_key_dict, observed(), request_data):
            shown.observe(chunk)
            if raw.buffer is None or shown.buffer is None:
                if published is not None:
                    published.ambiguous = True
            elif raw.finished and shown.finished and not terminal_seen:
                # The client can submit a continuation immediately after this yield.
                published = _remember_reply(cache, receipt, raw.buffer.getvalue(), shown.buffer.getvalue(), tokens)
                terminal_seen = True
            yield chunk

    async def _analyze_text_chunked(self, text, presidio_config, request_data):
        # Splitting here could bypass the service limit and hide a token boundary.
        raise GuardrailRaisedException(
            guardrail_name=self.guardrail_name,
            message="Text exceeds the PII transport limit",
            should_wrap_with_default_message=False,
        )

    async def apply_guardrail(self, inputs, request_data, input_type, logging_obj=None):
        # On the generic response path LiteLLM would scan the reply again
        # when there are no input labels to restore.
        if input_type == "response":
            tokens = (request_data.get("metadata") or {}).get("pii_tokens")
            receipt = getattr(tokens, "reply_parent", None)
            texts = inputs.get("texts", [])
            raw = texts[0] if receipt and len(texts) == 1 else None
            response = (await super().apply_guardrail(inputs, request_data, input_type, logging_obj)
                        if tokens else inputs)
            if raw is not None and _complete_reply(request_data, raw):
                cache = process_cache()
                if cache is not None:
                    _remember_reply(cache, receipt, raw, response["texts"][0], tokens)
            return response
        if input_type == "request":
            texts = inputs.get("texts", [])
            headers = (request_data.get("proxy_server_request") or {}).get("headers") or {}
            if headers.get("x-openwebui-task-protocol") or (len(texts) == 1 and WIRE_HEADER.match(texts[0])):
                if len(texts) != 1:
                    raise ValueError("Expected a single structured WebUI task")
                return await self._task_input(inputs, request_data, logging_obj)
            work = _input_work.get()
            if work and work.arguments:
                return await self._dialog_with_arguments(inputs, request_data, work.arguments, logging_obj)
            return await self._dialog_input(inputs, request_data, logging_obj)
        return await super().apply_guardrail(inputs, request_data, input_type, logging_obj)

    async def _task_input(self, inputs, data, logging_obj):
        headers = (data.get("proxy_server_request") or {}).get("headers") or {}
        task = decode_task(inputs["texts"][0], os.getenv("LITELLM_MASTER_KEY"),
                           headers.get("x-openwebui-user-id"), headers.get("x-openwebui-chat-id"))
        messages = list(task["messages"])
        history_length = len(messages)
        if task["prompt"] is not None:
            messages.append({"role": "user", "content": task["prompt"]})
        responses_start = len(messages)
        messages.extend({"role": "assistant", "content": answer} for answer in task["responses"])
        messages.append({"role": "user", "content": task["template"]})
        context = dict(data, model=task["model"], messages=messages,
                       metadata=dict(data.get("metadata") or {}))
        context["proxy_server_request"] = {"headers": {
            **headers, "x-openwebui-user-id": task["owner"], "x-openwebui-chat-id": task["chat"]}}
        protected = await self._dialog_input(
            {"texts": [m["content"] for m in messages], "structured_messages": messages}, context, logging_obj)
        values = protected["texts"]
        history = [dict(role=m["role"], content=t) for m, t in zip(task["messages"], values[:history_length], strict=True)]
        prompt = values[history_length] if task["prompt"] is not None else None
        inputs["texts"] = [render_task(values[-1], history, prompt, values[responses_start:-1])]
        tokens = context["metadata"].get("pii_tokens")
        if tokens is not None:
            tokens.reply_parent = None
            if tokens.has_technical_marker:
                # The task template may drop the only message containing a bound marker.
                tokens.has_technical_marker = contains_bound_marker(inputs["texts"][0], tokens)
            data.setdefault("metadata", {})["pii_tokens"] = tokens
        return inputs

    async def _dialog_input(self, inputs, request_data, logging_obj):
        namespace = _namespace(self, request_data)
        if namespace is not None:
            cache = process_cache()
            if cache is not None:
                return await self._prepare_inputs(cache, namespace, inputs, request_data)
        if self.output_parse_pii and os.getenv("PII_NAME_PSEUDONYMS", "1") != "0":
            book = self._tokens(request_data).names
            for text in inputs.get("texts", []):
                book.reserved |= bank_words(text)
                book.reserve_markers(text)
            roles = _plain_roles(inputs, request_data)
            values = []
            for i, text in enumerate(inputs.get("texts", [])):
                value, spans, _ = await self._detect(text, request_data)
                if (not roles or roles[i] in ("user", "assistant")) and (spans or value == text):
                    value = self._supplement(text, value, spans, request_data, {})
                values.append(value)
            inputs["texts"] = values
            return inputs
        return await super().apply_guardrail(inputs, request_data, "request", logging_obj)

    async def _prepare_inputs(self, cache, namespace, inputs, data):
        started = time.time()
        hits = 0
        counts = {}
        roles = _plain_roles(inputs, data)
        mask_only = all(action == "MASK" for action in self.pii_entities_config.values())
        parent = cache.root if roles and mask_only else None
        book = self._tokens(data).names
        # Reserve literal bank words even in later blocks before allocating the
        # first alias. A warm block contributes just its bounded bit mask.
        prepared = []
        ancestor = parent
        for i, text in enumerate(inputs.get("texts", [])):
            role = roles[i] if roles else None
            key = cache.key(namespace, text)
            entry = None
            if role == "assistant" and ancestor is not None:
                entry = cache.get(cache.key(namespace, text, ancestor))
                if entry is not None and entry.ambiguous:
                    entry = None
            if entry is None:
                entry = cache.get(key)
            bits = None
            if book is not None:
                bits = entry.bank_mask if entry and entry.bank_mask is not None else bank_words(text)
                book.reserved |= bits
                if entry is None or entry.has_markers is not False:
                    book.reserve_markers(text)
            prepared.append((role, key, entry, bits, ancestor))
            trusted = role == "system" and text == cache.system_template
            ancestor = _next_parent(ancestor, role, 0 if trusted else (entry.revision if entry else None))
        texts = []
        prefix = cache.root
        for i, text in enumerate(inputs.get("texts", [])):
            role, key, entry, bits, ancestor = prepared[i]
            if role == "system" and text == cache.system_template:
                # Revision zero is reserved for the operator's exact static template.
                value, revision = text, 0
            else:
                if role == "assistant" and (parent != ancestor or (entry and entry.ambiguous)):
                    reply = cache.get(cache.key(namespace, text, parent)) if parent is not None else None
                    entry = reply if reply is not None and not reply.ambiguous else cache.get(key)
                if entry is None:
                    value, entry, spans, reused = await self._fill(cache, key, text, data, counts)
                    hits += reused
                else:
                    value = self._replay(entry, text, data, counts)
                    spans = entry.spans
                    hits += 1
                if entry is not None and bits is not None:
                    entry.bank_mask = bits
                    if entry.has_markers is None:
                        entry.has_markers = "<" in text
                revision = entry.revision if entry else None
                if (book and book.sources and role in (None, "user", "assistant")
                        and not (entry and entry.receipt) and (spans or value == text)):
                    # Raw detector results share an exact-text key. Supplemental decisions
                    # belong to this particular occurrence in the selected branch.
                    value = self._supplement(text, value, spans, data, counts, cache, key, prefix, entry)
            texts.append(value)
            prefix = _next_parent(prefix, role or "text", revision)
            parent = _next_parent(parent, role, revision)
        if parent is not None:
            tokens = self._tokens(data)
            tokens.reply_parent = (namespace, parent)
        if hits:
            end = time.time()
            self.add_standard_logging_guardrail_information_to_request_data(
                guardrail_provider=self.guardrail_provider,
                guardrail_json_response={"cached_blocks": hits}, request_data=data,
                guardrail_status="success", start_time=started, end_time=end,
                duration=end - started, masked_entity_count=counts,
            )
        inputs["texts"] = texts
        return inputs

    async def _fill(self, cache, key, text, data, counts):
        async with cache.filling(key):
            entry = cache.get(key)
            if entry is not None:
                return self._replay(entry, text, data, counts), entry, entry.spans, True
            value, spans, bindings = await self._detect(text, data)
            entry = None
            if spans or value == text:
                entry = cache.put(key, spans, value if spans else None, bindings)
            return value, entry, spans, False

    async def _detect(self, text, data):
        spans = []
        bindings = {}
        marker = _recording.set((spans, bindings))
        try:
            value = await self.check_pii(text, self.output_parse_pii, None, data)
        finally:
            _recording.reset(marker)
        return value, tuple(spans), tuple(bindings.values())

    def _supplement(self, text, value, spans, data, counts, cache=None, key=None, prefix=None, base=None):
        book = self._tokens(data).names
        if not book.sources:
            return value
        decision = None
        if base is not None and prefix is not None:
            # The revision already identifies the exact base text. A second copy of
            # a long clean document need not be charged for each occurrence.
            decision = cache.key(key[0], "", b"forms" + prefix + base.revision.to_bytes(8, "big"))
            saved = cache.get(decision)
            if saved:
                if not saved.spans:
                    return value
                counts["NAME"] = counts.get("NAME", 0) + len(saved.spans) - len(spans)
                return self._replay(saved, text, data, {})
        end = 0
        extra = []
        for _, start, stop in spans:
            extra.extend(known_spans(text, book, end, start))
            end = stop
        extra.extend(known_spans(text, book, end))
        if not extra:
            if decision:
                cache.put(decision, ())
            return value
        merged = tuple(sorted((*spans, *extra), key=lambda s: s[1]))
        bindings = {}
        value = self._render(text, merged, data, {}, bindings)
        counts["NAME"] = counts.get("NAME", 0) + len(extra)
        if decision:
            cache.put(decision, merged, value, tuple(bindings.values()))
        return value

    def _finalize_presidio_anonymize_numbered_tokens(
        self, text, analyze_results, request_data, masked_entity_count
    ):
        spans = [(s.entity_type, s.start, s.end)
                 for s in _resolve_overlapping_spans(_analyze_items(analyze_results))]
        capture = _recording.get()
        if capture is not None:
            capture[0].extend(spans)
        return self._render(text, spans, request_data, masked_entity_count, capture[1] if capture else None)

    def _tokens(self, request_data):
        data = request_data if request_data is not None else {}
        if data.get("metadata") is None:
            data["metadata"] = {}
        tokens = data["metadata"].get("pii_tokens")
        if not isinstance(tokens, _NumberedTokens):
            namespace = _namespace(self, data)
            tokens = _NumberedTokens(tokens or {}, scope_seed(namespace) if namespace else secrets.token_bytes(16),
                                     os.getenv("PII_NAME_REGISTRY") if namespace else None)
            data["metadata"]["pii_tokens"] = tokens
        return tokens

    def _replay(self, entry, text, data, counts):
        if entry.rendered is not None:
            tokens = self._tokens(data)
            for kind, start, stop, expected, _ in entry.bindings:
                hint = expected if hasattr(expected, "mention") else None
                context = local_governor(text, start) if kind == "NAME" and " " in text[start:stop] else None
                if tokens.label_for(kind, text[start:stop], hint, context) != expected:
                    break
            else:
                for kind, _, _, _, count in entry.bindings:
                    counts[kind] = counts.get(kind, 0) + count
                return entry.rendered
        return self._render(text, entry.spans, data, counts)

    def _render(self, text, spans, request_data, masked_entity_count, bindings=None):
        if not spans:
            return text
        tokens = self._tokens(request_data)
        # Within this block, a directly detected full name can disambiguate
        # an earlier short span. Earlier messages have already been finalized.
        if tokens.names and len(spans) > 1:
            for kind, start, stop in spans:
                if kind == "NAME" and " " in text[start:stop]:
                    tokens.names.mask(text[start:stop], governor=local_governor(text, start))
        parts = []
        end = 0
        for kind, start, stop in spans:
            value = text[start:stop]
            context = local_governor(text, start) if kind == "NAME" and " " in value else None
            label = tokens.label_for(kind, value, governor=context)
            if bindings is not None:
                _add_binding(bindings, label, kind, start, stop)
            parts.extend((text[end:start], label))
            end = stop
            masked_entity_count[kind] = masked_entity_count.get(kind, 0) + 1
        parts.append(text[end:])
        return "".join(parts)
