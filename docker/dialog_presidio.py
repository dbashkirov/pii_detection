"""Reuse completed PII checks while binding numbered labels to the current request."""
import hashlib
import io
import json
import os
import re
import secrets
import sys
import time
from contextvars import ContextVar

from dialog_tasks import WIRE_HEADER, decode_task, render_task
from dialog_cache import process_cache
from dialog_names import NameBook, UnparsedLabel, bank_words, known_spans, replacements, scope_seed
from litellm.types.utils import ModelResponseStream
from litellm.exceptions import GuardrailRaisedException
from litellm.proxy.guardrails.guardrail_hooks.presidio import (
    OPTIONAL_PresidioPIIMasking,
    _analyze_items,
    _resolve_overlapping_spans,
)


_recording = ContextVar("presidio_recording", default=None)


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
        self.names = NameBook(seed, registry_path) if os.getenv("PII_NAME_PSEUDONYMS", "1") != "0" else None

    def __bool__(self):
        return len(self) > 0 or bool(self.names and self.names.reverse)

    def label_for(self, kind, value, hint=None):
        if kind == "NAME" and self.names is not None:
            alias = self.names.mask(value, hint)
            if alias is not None:
                return alias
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


class DialogPresidio(OPTIONAL_PresidioPIIMasking):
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
                delta = choice.delta
                content = delta.content
                tail = tails.setdefault(choice.index, _ReplyTail(limit))
                ready = tail.feed(content or "", tokens, final=choice.finish_reason is not None)
                if choice.finish_reason is not None:
                    tails.pop(choice.index)
                if ready or content is not None:
                    delta = delta.model_copy(update={"content": ready})
                    choice = choice.model_copy(update={"delta": delta})
                choices.append(choice)
            last = chunk
            yield chunk.model_copy(update={"choices": choices})
        # A provider may close cleanly without a terminal event. Deliver the
        # remaining text but do not manufacture a finish reason or a receipt.
        for index, tail in tails.items():
            ready = tail.feed("", tokens, final=True)
            if ready:
                yield ModelResponseStream(id=last.id, model=last.model, created=last.created,
                                          choices=[dict(index=index, finish_reason=None, delta={"content": ready})])

    async def async_post_call_streaming_iterator_hook(self, user_api_key_dict, response, request_data):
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
                if tokens.label_for(kind, text[start:stop], hint) != expected:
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
                    tokens.names.mask(text[start:stop])
        parts = []
        end = 0
        for kind, start, stop in spans:
            value = text[start:stop]
            label = tokens.label_for(kind, value)
            if bindings is not None:
                _add_binding(bindings, label, kind, start, stop)
            parts.extend((text[end:start], label))
            end = stop
            masked_entity_count[kind] = masked_entity_count.get(kind, 0) + 1
        parts.append(text[end:])
        return "".join(parts)
