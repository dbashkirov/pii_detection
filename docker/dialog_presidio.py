"""Use one numbered Presidio label per exact value and entity type in a request."""
from litellm.exceptions import GuardrailRaisedException
from litellm.proxy.guardrails.guardrail_hooks.presidio import (
    OPTIONAL_PresidioPIIMasking,
    _analyze_items,
    _resolve_overlapping_spans,
)


class _NumberedTokens(dict):
    """LiteLLM's label-to-original map, with a request-local index for masking."""

    def __init__(self, existing):
        super().__init__(existing)
        self.by_value = {
            (label[1:].rsplit("_", 1)[0], original): label
            for label, original in self.items()
        }
        self.next_number = len(self) + 1

    def label_for(self, kind, value):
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
        return label


class DialogPresidio(OPTIONAL_PresidioPIIMasking):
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
        if input_type == "response" and not (request_data.get("metadata") or {}).get("pii_tokens"):
            return inputs
        return await super().apply_guardrail(inputs, request_data, input_type, logging_obj)

    def _finalize_presidio_anonymize_numbered_tokens(
        self, text, analyze_results, request_data, masked_entity_count
    ):
        data = request_data if request_data is not None else {}
        if data.get("metadata") is None:
            data["metadata"] = {}
        tokens = data["metadata"].get("pii_tokens")
        if not isinstance(tokens, _NumberedTokens):
            tokens = _NumberedTokens(tokens or {})
            data["metadata"]["pii_tokens"] = tokens
        parts = []
        end = 0
        for span in _resolve_overlapping_spans(_analyze_items(analyze_results)):
            kind = span.entity_type
            value = text[span.start:span.end]
            parts.extend((text[end:span.start], tokens.label_for(kind, value)))
            end = span.end
            masked_entity_count[kind] = masked_entity_count.get(kind, 0) + 1
        parts.append(text[end:])
        return "".join(parts)
