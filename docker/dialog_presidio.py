"""Reuse completed PII checks while binding numbered labels to the current request."""
import hashlib
import io
import json
import os
import secrets
import sys
import time
from contextvars import ContextVar

from dialog_cache import process_cache
from dialog_names import NameBook, UnparsedLabel, bank_words, replacements, scope_seed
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

    def __init__(self, existing, seed):
        super().__init__(existing)
        self.by_value = {
            (label[1:].rsplit("_", 1)[0], original): label
            for label, original in self.items()
        }
        self.next_number = len(self) + 1
        self.names = NameBook(seed) if os.getenv("PII_NAME_PSEUDONYMS", "1") != "0" else None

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
                if label not in self:
                    break
            self[label] = value
            self.by_value[key] = label
        if kind == "NAME" and self.names is not None and value in self.names.unparsed:
            return UnparsedLabel(label)
        return label


class DialogPresidio(OPTIONAL_PresidioPIIMasking):
    @staticmethod
    def _unmask_pii_text(text, pii_tokens):
        if not getattr(pii_tokens, "names", None) or not pii_tokens.names.reverse:
            return OPTIONAL_PresidioPIIMasking._unmask_pii_text(text, pii_tokens)
        parts = []
        end = 0
        for start, stop, _, original in replacements(text, pii_tokens):
            parts.extend((text[end:start], original))
            end = stop
        # Keep the upstream truncated-numbered-token handling on the unmatched tail.
        tail = text[end:]
        bracket = tail.rfind("<")
        if bracket >= 0 and ">" not in tail[bracket:]:
            tail = tail[:bracket] + OPTIONAL_PresidioPIIMasking._unmask_pii_text(tail[bracket:], pii_tokens)
        return "".join(parts) + tail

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
            namespace = _namespace(self, request_data)
            if namespace is not None:
                cache = process_cache()
                if cache is not None:
                    return await self._prepare_inputs(cache, namespace, inputs, request_data)
            if self.output_parse_pii and os.getenv("PII_NAME_PSEUDONYMS", "1") != "0":
                book = self._tokens(request_data).names
                for text in inputs.get("texts", []):
                    book.reserved |= bank_words(text)
        return await super().apply_guardrail(inputs, request_data, input_type, logging_obj)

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
            prepared.append((role, key, entry, bits, ancestor))
            trusted = role == "system" and text == cache.system_template
            ancestor = _next_parent(ancestor, role, 0 if trusted else (entry.revision if entry else None))
        texts = []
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
                    value, entry, reused = await self._fill(cache, key, text, data, counts)
                    hits += reused
                else:
                    value = self._replay(entry, text, data, counts)
                    hits += 1
                if entry is not None and bits is not None:
                    entry.bank_mask = bits
                revision = entry.revision if entry else None
            texts.append(value)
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
                return self._replay(entry, text, data, counts), entry, True

            spans = []
            bindings = {}
            marker = _recording.set((spans, bindings))
            try:
                value = await self.check_pii(text, self.output_parse_pii, None, data)
            finally:
                _recording.reset(marker)
            entry = None
            if spans or value == text:
                entry = cache.put(key, tuple(spans), value if spans else None, tuple(bindings.values()))
            return value, entry, False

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
            tokens = _NumberedTokens(tokens or {}, scope_seed(namespace) if namespace else secrets.token_bytes(16))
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
