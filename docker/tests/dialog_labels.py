"""Run with the LiteLLM image from docker-compose.yml."""
import asyncio
import json
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import yaml

os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
from litellm.proxy.guardrails.guardrail_hooks.presidio import OPTIONAL_PresidioPIIMasking
from litellm.exceptions import GuardrailRaisedException
from litellm.proxy.guardrails.guardrail_registry import InMemoryGuardrailHandler
from litellm.types.guardrails import GuardrailEventHooks


CONFIG = Path(__file__).resolve().parents[1] / "litellm_config.yaml"
LEAD = "Сидорова Анна Викторовна"
ENGINEER = "Петров Иван Сергеевич"


async def analyze(guard, text, **kwargs):
    examples = {"NAME": (LEAD, ENGINEER), "EMAIL": ("User@example.ru", "user@example.ru")}
    return [
        {"entity_type": kind, "start": m.start(), "end": m.end(), "score": 1.0}
        for kind, values in examples.items()
        for value in values
        for m in re.finditer(re.escape(value), text)
    ]


async def anonymize(guard, text, analyze_results):
    for item in sorted(analyze_results, key=lambda r: r["start"], reverse=True):
        text = text[:item["start"]] + "<" + item["entity_type"] + ">" + text[item["end"]:]
    return {"text": text}


def configured_callbacks():
    config = yaml.safe_load(CONFIG.read_text(encoding="utf-8"))
    handler = InMemoryGuardrailHandler()
    entry = handler.initialize_guardrail(config["guardrails"][0], config_file_path=str(CONFIG))
    guard_id = entry["guardrail_id"]
    return [handler.guardrail_id_to_custom_guardrail[guard_id],
            *handler.guardrail_id_to_sibling_callbacks[guard_id]]


class DialogLabels(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.callbacks = configured_callbacks()

    def setUp(self):
        # Replace the two external PII service calls. LiteLLM loads the actual YAML,
        # applies its configured policy, builds labels and restores the response.
        self.enterContext(patch.object(OPTIONAL_PresidioPIIMasking, "analyze_text", analyze))
        self.enterContext(patch.object(OPTIONAL_PresidioPIIMasking, "_post_presidio_anonymize", anonymize))

    async def apply(self, texts, data, direction):
        event = GuardrailEventHooks.pre_call if direction == "request" else GuardrailEventHooks.post_call
        inputs = {"texts": texts}
        for callback in self.callbacks:
            if callback.should_run_guardrail(data=data, event_type=event):
                inputs = await callback.apply_guardrail(inputs, data, direction)
        return inputs["texts"]

    async def test_roles_and_repeated_mentions_round_trip(self):
        data = {"model": "echo"}
        originals = [f"Руководитель проекта — {LEAD}.", "Понял.",
                     f"Исполнитель — {ENGINEER}. Руководитель — {LEAD}. Ответственный — {ENGINEER}."]
        first, middle, last = await self.apply(originals, data, "request")
        lead, = re.findall(r"<NAME_\d+>", first)
        engineer, repeated_lead, repeated_engineer = re.findall(r"<NAME_\d+>", last)
        self.assertNotEqual(lead, engineer)
        self.assertEqual((repeated_lead, repeated_engineer), (lead, engineer))
        self.assertEqual(middle, "Понял.")
        self.assertEqual(await self.apply([f"{engineer} подчиняется {lead}."], data, "response"),
                         [f"{ENGINEER} подчиняется {LEAD}."])

    async def test_exact_email_values_and_request_isolation(self):
        first, second = {"model": "echo"}, {"model": "echo"}
        (upper, lower), (other,) = await asyncio.gather(
            self.apply(["User@example.ru", "user@example.ru"], first, "request"),
            self.apply([LEAD], second, "request"),
        )
        self.assertNotEqual(upper, lower)
        self.assertRegex(other, r"^<NAME_\d+>$")
        self.assertEqual(await self.apply([upper, lower, other], first, "response"),
                         ["User@example.ru", "user@example.ru", other])
        self.assertEqual(await self.apply([upper, other], second, "response"), [upper, LEAD])

    async def test_input_only_policy_preserves_new_names_in_the_reply(self):
        data = {"model": "echo"}
        await self.apply(["Понял."], data, "request")
        self.assertEqual(await self.apply([ENGINEER], data, "response"), [ENGINEER])

    async def test_numbering_does_not_reindex_previous_values(self):
        class CountedName(str):
            hashes = 0

            def __hash__(self):
                self.hashes += 1
                return super().__hash__()

        previous = CountedName(ENGINEER)
        data = {"model": "echo", "metadata": {"pii_tokens": {"<NAME_1>": previous}}}
        self.assertEqual(await self.apply([ENGINEER], data, "request"), ["<NAME_1>"])
        previous.hashes = 0
        self.assertEqual(await self.apply([LEAD, "user@example.ru", LEAD], data, "request"),
                         ["<NAME_2>", "<EMAIL_3>", "<NAME_2>"])
        self.assertEqual(previous.hashes, 0)


class DialogTransport(unittest.IsolatedAsyncioTestCase):
    async def test_service_owns_window_boundaries(self):
        from aiohttp import web

        guard = configured_callbacks()[0]
        text = "a " * 249998 + "fixture@example.org, конец"
        received = []

        async def service(request):
            payload = await request.json()
            received.append(len(payload["text"]))
            return web.json_response([])

        server = web.Application(client_max_size=2_000_000)
        server.router.add_post("/analyze", service)
        runner = web.AppRunner(server)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = runner.addresses[0][1]
        with patch.object(guard, "presidio_analyzer_api_base", f"http://127.0.0.1:{port}/"):
            self.addAsyncCleanup(guard._close_http_session)
            await guard.analyze_text(text, None, {})
            self.assertEqual(received, [len(text)])
            with patch.object(guard, "presidio_analyze_chunk_size_bytes", 100):
                with self.assertRaises(GuardrailRaisedException):
                    await guard.analyze_text(text, None, {})
            self.assertEqual(received, [len(text)])


async def check_live_service(url):
    """Run the actual input/output hooks against an isolated PII service."""
    callbacks = configured_callbacks()
    sentence = "Отчёт принят. "
    serialized = len(json.dumps(sentence, ensure_ascii=True)) - 2
    count, spaces = divmod(499996, serialized)
    prefix = sentence * count + " " * spaces
    suffix = ", спасибо."
    document = prefix + "fixture@example.org" + suffix
    data = {"model": "echo"}
    inputs = {"texts": [document]}
    try:
        for callback in callbacks:
            callback.presidio_analyzer_api_base = callback.presidio_anonymizer_api_base = url
            if callback.should_run_guardrail(data=data, event_type=GuardrailEventHooks.pre_call):
                inputs = await callback.apply_guardrail(inputs, data, "request")
        masked, = inputs["texts"]
        assert masked.startswith(prefix) and masked.endswith(suffix)
        assert re.fullmatch(r"<EMAIL_\d+>", masked[len(prefix):-len(suffix)])
        for callback in callbacks:
            if callback.should_run_guardrail(data=data, event_type=GuardrailEventHooks.post_call):
                inputs = await callback.apply_guardrail(inputs, data, "response")
        assert inputs["texts"] == [document]
    finally:
        for callback in callbacks:
            await callback._close_http_session()
    print("Real LiteLLM hooks + PII service: complete round-trip OK")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--live"]:
        asyncio.run(check_live_service(sys.argv[2]))
        sys.exit(0)
    if len(sys.argv) > 1:
        CONFIG = Path(sys.argv.pop(1)).resolve()
    unittest.main()
