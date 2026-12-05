"""Use one numbered Presidio label per exact value and entity type in a request."""
from litellm.proxy.guardrails.guardrail_hooks.presidio import (
    OPTIONAL_PresidioPIIMasking,
    _analyze_items,
    _resolve_overlapping_spans,
)


class DialogPresidio(OPTIONAL_PresidioPIIMasking):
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
        tokens = data["metadata"].setdefault("pii_tokens", {})
        # Rebuild the lookup from the native restoration map. No PII is stored
        # on the callback instance, which is shared by concurrent requests.
        by_value = {
            (label[1:].rsplit("_", 1)[0], original): label
            for label, original in tokens.items()
        }
        parts = []
        end = 0
        number = len(tokens) + 1
        for span in _resolve_overlapping_spans(_analyze_items(analyze_results)):
            kind = span.entity_type
            value = text[span.start:span.end]
            key = (kind, value)
            if key not in by_value:
                label = f"<{kind}_{number}>"
                while label in tokens:
                    number += 1
                    label = f"<{kind}_{number}>"
                tokens[label] = value
                by_value[key] = label
                number += 1
            parts.extend((text[end:span.start], by_value[key]))
            end = span.end
            masked_entity_count[kind] = masked_entity_count.get(kind, 0) + 1
        parts.append(text[end:])
        return "".join(parts)
