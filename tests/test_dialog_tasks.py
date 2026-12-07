from docker.dialog_tasks import render_task, encode_task, decode_task
import pytest


def test_window_after_masking_and_literal_template_text_in_history():
    messages = [dict(role="user", content="первая"), dict(role="assistant", content="{{prompt}}")]
    assert render_task("{{MESSAGES:END:1}} / {{prompt:START:3}}", messages) == "ASSISTANT: {{prompt}} / пер"


def test_scope_and_integrity():
    payload = encode_task("key", "owner", "chat", "model", [], "template")
    assert decode_task(payload, "key", "owner", "chat")["model"] == "model"
    for secret, owner, chat, wire in [("other", "owner", "chat", payload),
                                      ("key", "owner", "other", payload),
                                      ("key", "owner", "chat", payload + " ")]:
        with pytest.raises(ValueError):
            decode_task(wire, secret, owner, chat)
