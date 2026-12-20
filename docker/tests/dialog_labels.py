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
    async def test_unchecked_outputs_and_ambiguous_sources_rejected(self):
        from fastapi import HTTPException
        from types import SimpleNamespace
        files = self.callbacks[0].files
        for result in ({"type":"code_interpreter_call", "outputs":[{"type":"image","url":"remote"}]},
                       {"content":[{"type":"output_file", "file_id":"x", "file_data":"abc"}]},
                       {"content":[{"type":"file", "file":{"file_data":"X"}, "file_url":"remote"}]},
                       {"file":{"filename":"direct.txt", "file_data":"A"}}):
            with self.assertRaises(HTTPException) as error:
                await files.reply({}, SimpleNamespace(api_key="local"), {"output":[result]})
            self.assertEqual(error.exception.status_code, 400)

    async def test_structured_text_delivery_preserves_documents(self):
        import base64
        from types import SimpleNamespace
        files = self.callbacks[0].files
        original = {"csv":"id,contact\r\n1,User@example.ru\r\n", "json":'{"n":[1,2],"email":"User@example.ru"}'}
        for ext, text in original.items():
            parts = [{"type":"file","file":{"filename":"input."+ext,
                      "file_data":base64.b64encode(text.encode()).decode()}}]
            await files.request({"messages":[dict(role="user",content=parts)]}, SimpleNamespace(api_key="local"), False)
            actual = parts[0]["text"]
            expected = text.replace("User@example.ru", "<EMAIL_1>")
            if ext == "json":
                self.assertEqual(json.loads(actual), json.loads(expected))
            else:
                self.assertEqual(actual, expected)

    async def test_native_file_shares_labels_and_only_restores_known_values(self):
        import base64
        from types import SimpleNamespace
        from pii_documents.gateway import FileGateway
        def part(text):
            return dict(type="file", file={"filename": "User@example.ru.txt",
                                           "file_data": base64.b64encode(text.encode()).decode()})
        def read(item):
            return base64.b64decode(item["file"]["file_data"].split(",")[-1]).decode()
        with patch.dict(os.environ, {"PII_FILE_DELIVERY": "file"}):
            files = FileGateway(self.callbacks[0])
        auth = SimpleNamespace(api_key="local")
        body = [dict(type="text", text="User@example.ru"), part("User@example.ru")]
        data = {"messages": [dict(role="user", content=body)]}
        await files.request(data, auth, False)
        self.assertEqual(read(body[1]), "<EMAIL_1>")
        self.assertEqual(body[0]["text"], read(body[1]))
        self.assertEqual(body[1]["file"]["filename"], "document.txt")
        reply = part("<EMAIL_1> and user@example.ru")
        await files.reply(data, auth, {"choices":[{"message":{"content":[reply]}}]})
        self.assertRegex(read(reply), r"^User@example.ru and <EMAIL_\d+>$")

    async def test_file_chunks_are_never_passed_through(self):
        from fastapi import HTTPException
        from pii_documents.gateway import check_stream
        check_stream({"choices":[{"delta":{"content":"OK"}}]})
        for field in ({"content":[{"type":"file"}]}, {"images":[{"url":"opaque"}]},
                      {"annotations":[{"file_id":"opaque"}]}):
            with self.assertRaises(HTTPException):
                check_stream({"choices":[{"delta":field}]})

    async def test_case_government_in_both_cases_and_warm_replay(self):
        import copy
        async def detected(guard, text, **kwargs):
            return [dict(entity_type="NAME", start=m.start(), end=m.end(), score=1)
                    for m in re.finditer(r"Валентин[ау] Белов[ау]", text)]
        data = {"model": "echo", "metadata": {"user_api_key": "test-key"}, "proxy_server_request": {
            "headers": {"x-openwebui-user-id": "owner", "x-openwebui-chat-id": "kinship"}}}
        first, second = "Жена — Валентина Белова.", "Пригласили жену — Валентину Белову."
        controls = ["В списке Валентина Белова.", "Жена приехала. Валентина Белова.",
                    "Книга — Валентина Белова.", "Пришли гости — Валентина Белова."]
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}), \
                patch.object(OPTIONAL_PresidioPIIMasking, "analyze_text", detected):
            for attempt in range(2):
                turn = copy.deepcopy(data)
                lines = [*controls, first, second]
                result = await self.apply(lines, turn, "request")
                for masked in result[:len(controls)]:
                    self.assertRegex(masked, r"<NAME_\d+>")
                nominative = result[-2].split("— ")[1][:-1]
                accusative = result[-1].split("— ")[1][:-1]
                self.assertRegex(nominative, r"^[А-ЯЁ][а-яё]+ [А-ЯЁ][а-яё]+$")
                self.assertNotEqual(nominative, "Валентина Белова")
                self.assertNotEqual(accusative, nominative)
                self.assertEqual(await self.apply([accusative, nominative], turn, "response"),
                                 ["Валентину Белову", "Валентина Белова"])
                masculine, = await self.apply(["Едем к Валентину Белову."], turn, "request")
                alias = masculine.removeprefix("Едем к ").removesuffix(".")
                self.assertRegex(alias, r"^[А-ЯЁ][а-яё]+ [А-ЯЁ][а-яё]+$")
                self.assertNotEqual(alias, accusative)
                self.assertEqual(await self.apply([alias], turn, "response"), ["Валентину Белову"])
                for head in ("Победительница", "Врач", "Докладчик"):
                    notice, = await self.apply([head + " — Валентина Белова."], turn, "request")
                    self.assertEqual(notice, head + " — " + nominative + ".")
                guest, = await self.apply(["Наградили финалистку — Валентину Белову."], turn, "request")
                self.assertEqual(guest, "Наградили финалистку — " + accusative + ".")

    @classmethod
    def setUpClass(cls):
        cls.callbacks = configured_callbacks()

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "0"}))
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

    async def test_literal_task_protocol_name_is_ordinary_chat(self):
        text = "pii-webui-task/v1\nЧто значит эта строка?"
        self.assertEqual(await self.apply([text], {"model":"echo"}, "request"), [text])

    async def test_explicit_output_scanning_masks_new_values_without_input_labels(self):
        from litellm.types.utils import ModelResponse

        guard = self.callbacks[0]
        response = ModelResponse(choices=[{"message": {"role": "assistant", "content": ENGINEER}}])
        with patch.object(guard, "apply_to_output", True), patch.object(guard, "output_parse_pii", False):
            result = await guard.async_post_call_success_hook({}, None, response)
        self.assertEqual(result.choices[0].message.content, "<NAME>")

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

    async def test_case_aware_name_on_the_configured_guardrail(self):
        data = {"model": "echo"}
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
            masked, = await self.apply([ENGINEER], data, "request")
            self.assertRegex(masked, r"^[А-ЯЁ][а-яё]+ [А-ЯЁ][а-яё]+ [А-ЯЁ][а-яё]+$")
            self.assertNotEqual(masked, ENGINEER)
            greeting = "Уважаемый " + " ".join(masked.split()[1:]) + "!"
            self.assertEqual(await self.apply([greeting], data, "response"), ["Уважаемый Иван Сергеевич!"])

    async def test_confirmed_names_are_masked_beside_unmarked_common_nouns(self):
        examples = (
            ("Роман Белов", "Роман", "Роман вышел в мае. Я прочитал этот роман."),
            ("Вера Белова", "Вера", "Вера в успех помогла команде."),
            ("Надежда Белова", "Надежда", "Надежда на оттепель ещё есть."),
            ("Любовь Белова", "Любовь", "Любовь к музыке их объединила."),
            ("Иван Мороз", "Мороз", "Мороз усилился. К утру обещали мороз."),
        )
        for full, short, prose in examples:
            with self.subTest(full=full):
                source = f"{full}\n{short} на связи.\n{prose}"

                async def detect(guard, text, **kwargs):
                    self.assertEqual(text, source)
                    return [dict(entity_type="NAME", start=0, end=len(full), score=1),
                            dict(entity_type="NAME", start=len(full) + 1,
                                 end=len(full) + 1 + len(short), score=1)]

                data = {"model": "echo", "metadata": {"user_api_key": "test-key"}, "proxy_server_request": {
                    "headers": {"x-openwebui-user-id": "owner", "x-openwebui-chat-id": "homonyms"}}}
                with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}), \
                        patch.object(OPTIONAL_PresidioPIIMasking, "analyze_text", detect):
                    masked, = await self.apply([source], data, "request")
                    person, standalone, common = masked.split("\n")
                    for part in full.split():
                        self.assertNotRegex(person, rf"\b{re.escape(part)}\b")
                    self.assertNotIn(short, standalone)
                    self.assertTrue(standalone.endswith(" на связи."))
                    self.assertEqual(common, prose)
                    self.assertEqual(await self.apply([masked], data, "response"), [source])

    async def test_literal_alias_in_a_later_block_survives_round_trip_on_a_cache_hit(self):
        data = {"model": "echo", "metadata": {"user_api_key": "test-key"}, "proxy_server_request": {
            "headers": {"x-openwebui-user-id": "owner", "x-openwebui-chat-id": "literal"}}}
        import copy
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
            candidate, = await self.apply([ENGINEER], copy.deepcopy(data), "request")
            fresh = copy.deepcopy(data)
            actual, literal = await self.apply([ENGINEER, "Шаблон: " + candidate], fresh, "request")
            self.assertNotEqual(actual, candidate)
            self.assertEqual(await self.apply([literal + "; " + actual], fresh, "response"),
                             ["Шаблон: " + candidate + "; " + ENGINEER])

    async def test_evidence_only_changes_later_occurrences_after_lru_and_ttl(self):
        import copy
        import dialog_cache
        data = {"model": "echo", "metadata": {"user_api_key": "test-key"}, "proxy_server_request": {
            "headers": {"x-openwebui-user-id": "owner", "x-openwebui-chat-id": "eviction"}}}
        short = "Передай Петрову. Иван-град. В подписи Иван."
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
            self.assertEqual(await self.apply([short], copy.deepcopy(data), "request"), [short])
            previous = None
            for mode in ("warm", "LRU", "TTL"):
                cache = dialog_cache.process_cache()
                if mode == "LRU":
                    old = set(cache.entries)
                    with patch.object(cache, "limit", cache.used):
                        for k in range(len(old) + 2):
                            filler = "x" * (cache.limit // 2) + str(k)
                            cache.put(cache.key(b"pressure", filler), ())
                    self.assertTrue(old.isdisjoint(cache.entries))
                if mode == "TTL":
                    for entry in cache.entries.values():
                        entry.expires = cache.loop.time() - 1
                    cache.expire()
                request = copy.deepcopy(data)
                result = await self.apply([short, ENGINEER, short], request, "request")
                self.assertEqual(result[0], short)
                self.assertNotIn("Петрову", result[2])
                self.assertIn("Иван-град.", result[2])
                self.assertEqual(await self.apply(result[2:], request, "response"), [short])
                if previous:
                    self.assertEqual(result, previous)
                previous = result
            self.assertEqual(await self.apply([short], copy.deepcopy(data), "request"), [short])

    async def test_new_given_name_next_to_a_confirmed_surname(self):
        for scoped in (True, False):
            data = {"model": "echo"}
            if scoped:
                data.update(metadata={"user_api_key": "test-key"}, proxy_server_request={"headers": {
                    "x-openwebui-user-id": "owner", "x-openwebui-chat-id": "family"}})
            with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
                result = await self.apply([ENGINEER, "С нами Инга Петрова.", "Напомни Инге."], data, "request")
                self.assertNotIn("Инга", result[1])
                self.assertNotIn("Петрова", result[1])
                self.assertNotIn("Инге", result[2])
                self.assertEqual(await self.apply(result, data, "response"),
                                 [ENGINEER, "С нами Инга Петрова.", "Напомни Инге."])

    async def test_stream_delivers_text_before_provider_finishes(self):
        from litellm.types.utils import ModelResponseStream
        data = {"model": "echo"}
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
            alias, = await self.apply([ENGINEER], data, "request")
        raw = "^" + alias.split()[0] + r"\_" + alias.split()[1] + "!"
        gate = asyncio.Event()
        async def provider():
            def event(text, stop=None):
                return ModelResponseStream(choices=[dict(index=0, finish_reason=stop, delta={"content":text})])
            yield event("Начинаем. ")
            await gate.wait()
            for char in raw:
                yield event(char)
            yield event("", "stop")
        out = self.callbacks[-1].async_post_call_streaming_iterator_hook(None, provider(), data)
        first = await asyncio.wait_for(anext(out), 1)
        self.assertEqual(first.choices[0].delta.content, "Начинаем. ")
        gate.set()
        chunks = [c async for c in out]
        self.assertEqual("".join(c.choices[0].delta.content or "" for c in chunks), "^Петров" + r"\_" + "Иван!")
        self.assertEqual(chunks[-1].choices[0].finish_reason, "stop")

    async def test_interleaved_reasoning_and_parallel_tool_arguments(self):
        from litellm.types.utils import ModelResponseStream
        data = {"model": "echo"}
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
            name, = await self.apply([ENGINEER], data, "request")
        tokens = data["metadata"]["pii_tokens"]
        private = 'отдел "А"\\архив\nэтаж 2'
        marker = tokens.label_for("ADDRESS", private)
        surname = name.split()[0]
        # A schema key may happen to match an alias. Only string values are personal data.
        args = [json.dumps({surname: [surname, marker]}), json.dumps({"to": marker})]
        async def provider():
            for i in range(max(len(surname), *map(len, args))):
                calls = [dict(index=j, function={"arguments": a[i]}) for j, a in enumerate(args) if i < len(a)]
                delta = dict(tool_calls=calls or None, reasoning_content=surname[i:i+1])
                yield ModelResponseStream(choices=[dict(index=0, delta=delta, finish_reason=None)])
            yield ModelResponseStream(choices=[dict(index=0, delta={}, finish_reason="tool_calls")])
        parts = ["", ""]
        reasoning = ""
        async for event in self.callbacks[-1].async_post_call_streaming_iterator_hook(None, provider(), data):
            delta = event.choices[0].delta
            reasoning += getattr(delta, "reasoning_content", "") or ""
            for call in delta.tool_calls or []:
                parts[call.index] += call.function.arguments or ""
        self.assertEqual(reasoning, "Петров")
        self.assertEqual([json.loads(s) for s in parts], [{surname: ["Петров", private]}, {"to": private}])
        self.assertEqual(event.choices[0].finish_reason, "tool_calls")

    async def test_reasoning_only_and_json_tool_reply(self):
        from litellm.types.utils import ModelResponse
        data = {"model": "echo"}
        marker, = await self.apply(["User@example.ru"], data, "request")
        quoted = data["metadata"]["pii_tokens"].label_for("ADDRESS", 'ул. "Мира"')
        response = ModelResponse(choices=[
            dict(index=0, message=dict(role="assistant", content=None, reasoning_content=marker)),
            dict(index=1, message=dict(role="assistant", content=None, tool_calls=[
                dict(id="tc1", type="function", function=dict(name="send", arguments=json.dumps({marker: quoted})))
            ])),
        ])
        result = await self.callbacks[-1].async_post_call_success_hook(data, None, response)
        self.assertEqual(result.choices[0].message.reasoning_content, "User@example.ru")
        call = result.choices[1].message.tool_calls[0]
        self.assertEqual((call.id, call.function.name), ("tc1", "send"))
        self.assertEqual(json.loads(call.function.arguments), {marker: 'ул. "Мира"'})

    async def test_stream_choices_usage_and_long_identifiers(self):
        from litellm.types.utils import ModelResponseStream
        callback = self.callbacks[-1]
        data = {"model": "echo"}
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
            natural, email = await self.apply([ENGINEER, "User@example.ru"], data, "request")
        a, b, _ = natural.split()
        raw = ["пример-" + "x" * 1200 + "_" + a + " " + a + r"\_" + b, email + " " + b]
        expected = await self.apply(raw, data, "response")
        for size in (1, 2, 7, 101):
            async def provider():
                for offset in range(0, max(map(len, raw)), size):
                    items = [dict(index=i, delta={"content":line[offset:offset+size]}, finish_reason=None)
                             for i, line in enumerate(raw) if offset < len(line)]
                    yield ModelResponseStream(choices=items)
                yield ModelResponseStream(choices=[dict(index=i, delta={}, finish_reason="stop") for i in range(2)])
                yield ModelResponseStream(choices=[], usage={"total_tokens": 42})
            pieces = [[], []]
            async for event in callback.async_post_call_streaming_iterator_hook(None, provider(), data):
                for choice in event.choices:
                    pieces[choice.index].append(choice.delta.content or "")
            self.assertEqual(["".join(p) for p in pieces], expected)
            self.assertEqual(event.usage.total_tokens, 42)

    async def test_warm_repeated_clean_paragraph_never_reenters_secondary_matcher(self):
        import copy
        from unittest.mock import Mock
        globals_used = self.callbacks[0]._supplement.__globals__
        data = {"model": "echo", "metadata": {"user_api_key": "test-key"}, "proxy_server_request": {
            "headers": {"x-openwebui-user-id": "owner", "x-openwebui-chat-id": "warm-repeat"}}}
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
            for size in (100, 500, 2000):
                blocks = [ENGINEER] + ["Принято, продолжай."] * size
                first = await self.apply(blocks, copy.deepcopy(data), "request")
                with patch.dict(globals_used, known_spans=Mock(side_effect=AssertionError("warm scan"))), \
                        patch.object(OPTIONAL_PresidioPIIMasking, "analyze_text", side_effect=AssertionError("warm NER")):
                    self.assertEqual(await self.apply(blocks, copy.deepcopy(data), "request"), first)

    async def test_warm_name_reuses_dictionary_analysis_and_selected_alias(self):
        import copy
        import dialog_names
        data = {"model": "echo", "metadata": {"user_api_key": "test-key"}, "proxy_server_request": {
            "headers": {"x-openwebui-user-id": "owner", "x-openwebui-chat-id": "warm-name"}}}
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
            cached = await self.apply([ENGINEER], copy.deepcopy(data), "request")
            with patch.object(dialog_names, "analyze", side_effect=AssertionError("reparsed old name")), \
                    patch.object(dialog_names.NameBook, "_choose", side_effect=AssertionError("rebuilt alias")):
                self.assertEqual(await self.apply([ENGINEER], copy.deepcopy(data), "request"), cached)

    async def test_unrelated_new_name_does_not_rerender_a_warm_long_document(self):
        import copy
        import dialog_cache
        long_text = "Сообщили Ивану. " * 2048
        data = {"model": "echo", "metadata": {"user_api_key": "test-key"}, "proxy_server_request": {
            "headers": {"x-openwebui-user-id": "owner", "x-openwebui-chat-id": "long-document"}}}
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}):
            before = await self.apply([ENGINEER, long_text], copy.deepcopy(data), "request")
            self.assertNotIn("Ивану", before[1])
            cache = dialog_cache.process_cache()
            after = await self.apply([ENGINEER, long_text, LEAD], copy.deepcopy(data), "request")
            self.assertTrue(after[1] is before[1], "the cached document was rebuilt")
            branch = await self.apply([LEAD, long_text], copy.deepcopy(data), "request")
            self.assertEqual(branch[1], long_text)
            self.assertEqual(await self.apply([ENGINEER, long_text], copy.deepcopy(data), "request"), before)
            self.assertLessEqual(cache.used, cache.limit)
            self.assertEqual(cache.used, sum(entry.weight for entry in cache.entries.values()))
            while cache.entries:
                cache.drop_oldest()
            self.assertEqual(cache.used, 0)

    async def test_an_initially_ambiguous_confirmed_span_uses_the_later_full_name(self):
        async def detect(guard, text, **kwargs):
            return [dict(entity_type="NAME", start=m.start(), end=m.end(), score=1)
                    for m in re.finditer("Петрову|" + ENGINEER, text)]
        data = {"model": "echo"}
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}), \
                patch.object(OPTIONAL_PresidioPIIMasking, "analyze_text", detect):
            line, = await self.apply(["Петрову. " + ENGINEER], data, "request")
            short, full = line.split(". ")
            self.assertEqual(short, full.split()[0] + "у")
            self.assertEqual(await self.apply([short], data, "response"), ["Петрову"])

    async def test_warm_ambiguous_name_keeps_neutral_label_without_reparsing(self):
        import copy
        import dialog_names
        async def ambiguous(guard, text, **kwargs):
            return [dict(entity_type="NAME", start=0, end=len(text), score=1)]
        data = {"model": "echo", "metadata": {"user_api_key": "test-key"}, "proxy_server_request": {
            "headers": {"x-openwebui-user-id": "owner", "x-openwebui-chat-id": "ambiguous"}}}
        with patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "1"}), \
                patch.object(OPTIONAL_PresidioPIIMasking, "analyze_text", ambiguous):
            first = await self.apply(["Саша"], copy.deepcopy(data), "request")
            self.assertEqual(first, ["<NAME_1>"])
            with patch.object(dialog_names, "analyze", side_effect=AssertionError("reparsed ambiguous name")):
                again = copy.deepcopy(data)
                self.assertEqual(await self.apply(["Саша"], again, "request"), first)
                self.assertEqual(await self.apply(first, again, "response"), ["Саша"])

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


class DialogCacheContracts(unittest.IsolatedAsyncioTestCase):
    async def test_files_and_prompt_share_new_analysis_budget(self):
        import base64
        from fastapi import HTTPException
        from types import SimpleNamespace

        async def submit(text, prompt):
            payload = base64.b64encode(text.encode()).decode()
            parts = [dict(type="text", text=prompt),
                     dict(type="file", file=dict(filename="memo.txt", file_data=payload))]
            request = dict(model="echo", messages=[dict(role="user", content=parts)])
            await self.guard.async_pre_call_hook(SimpleNamespace(api_key="local"), None, request, "acompletion")

        with patch.dict(os.environ, {"PII_MAX_NEW_CHARS": "10"}):
            await submit("письмо", "тема")  # Exactly ten Unicode characters.
            self.calls.clear()
            with self.assertRaises(HTTPException) as error:
                await submit("записка", "ответ")
            self.assertEqual(error.exception.status_code, 413)
            self.assertEqual(self.calls, ["записка"])
            self.calls.clear()
            await submit("письмо", "обсуждение")
            self.assertEqual(self.calls, ["обсуждение"])

    def setUp(self):
        self.enterContext(patch.dict(os.environ, {"PII_NAME_PSEUDONYMS": "0"}))
        self.guard = configured_callbacks()[0]
        self.calls = []
        self.mask_calls = []
        self.fail_once = False

        async def service(guard, text, **kwargs):
            self.calls.append(text)
            await asyncio.sleep(0)
            if self.fail_once:
                self.fail_once = False
                raise RuntimeError("analyzer unavailable")
            return await analyze(guard, text, **kwargs)

        async def mask(guard, text, analyze_results):
            self.mask_calls.append(text)
            return await anonymize(guard, text, analyze_results)

        self.enterContext(patch.object(OPTIONAL_PresidioPIIMasking, "analyze_text", service))
        self.enterContext(patch.object(OPTIONAL_PresidioPIIMasking, "_post_presidio_anonymize", mask))

    def request(self, owner="owner", chat="chat", principal="verified-key"):
        return {"model": "echo", "metadata": {"user_api_key": principal},
                "proxy_server_request": {"headers": {
                    "x-openwebui-user-id": owner, "x-openwebui-chat-id": chat}}}

    async def turn(self, texts, data=None):
        data = self.request() if data is None else data
        result = await self.guard.apply_guardrail({"texts": texts}, data, "request")
        return result["texts"]

    async def test_warm_history_and_clean_blocks_use_no_pii_http(self):
        await self.turn([LEAD, "чисто"])
        self.calls.clear()
        self.mask_calls.clear()
        result = await self.turn([LEAD, "чисто", ENGINEER, "ещё один вопрос"])
        self.assertEqual(self.calls, [ENGINEER, "ещё один вопрос"])
        self.assertEqual(self.mask_calls, [ENGINEER])
        self.assertEqual(result, ["<NAME_1>", "чисто", "<NAME_2>", "ещё один вопрос"])
        self.calls.clear()
        self.mask_calls.clear()
        self.assertEqual(await self.turn([ENGINEER, LEAD]), ["<NAME_1>", "<NAME_2>"])
        self.assertEqual((self.calls, self.mask_calls), ([], []))

    async def test_changes_in_middle_and_scope_cannot_reuse_clean(self):
        prefix, suffix = "a " * 32, " b" * 32
        a = prefix + "x" * len(LEAD) + suffix
        b = prefix + LEAD + suffix
        await self.turn([a])
        for data in (self.request(), self.request(chat="second"), self.request(owner="second"),
                     self.request(principal="other-key")):
            self.assertIn("<NAME_1>", (await self.turn([b], data))[0])
        self.assertEqual(self.calls, [a, b, b, b, b])
        self.calls.clear()
        self.assertEqual(await self.turn([a, b]), [a, prefix + "<NAME_1>" + suffix])
        self.assertEqual(self.calls, [])

    async def test_simultaneous_miss_and_failed_retry(self):
        self.fail_once = True
        with self.assertRaises(RuntimeError):
            await self.turn([LEAD])
        first, second = await asyncio.gather(self.turn([LEAD]), self.turn([LEAD]))
        self.assertEqual(first, second)
        self.assertEqual(self.calls, [LEAD, LEAD])

    async def test_hot_document_does_not_rebuild_a_megabyte_of_masked_text(self):
        class Document(str):
            copied = 0

            def __getitem__(self, selection):
                result = super().__getitem__(selection)
                if isinstance(selection, slice):
                    self.copied += len(result)
                return result

        text = Document("x" * 500000 + LEAD + "y" * (500000 - len(LEAD)))
        first, = await self.turn([text])
        self.assertIn("<NAME_1>", first)
        self.calls.clear()
        text.copied = 0
        for i in range(20):
            replay = await self.turn([text, f"ход {i}"])
            self.assertEqual(replay[0], first)
        self.assertEqual(self.calls, [f"ход {i}" for i in range(20)])
        self.assertLess(text.copied, 20 * 256)

    async def test_a_warm_request_logs_one_summary_with_actual_entity_counts(self):
        await self.turn([LEAD, "чисто"])
        with patch.object(self.guard, "add_standard_logging_guardrail_information_to_request_data",
                          wraps=self.guard.add_standard_logging_guardrail_information_to_request_data) as trace:
            await self.turn([LEAD, "чисто"] * 50)
        self.assertEqual(trace.call_count, 1)
        event = trace.call_args.kwargs
        self.assertEqual(event["guardrail_json_response"]["cached_blocks"], 100)
        self.assertEqual(event["masked_entity_count"], {"NAME": 50})

    async def test_missing_scope_runs_normally_and_mask_to_block_is_enforced(self):
        for _ in range(2):
            await self.turn([LEAD], self.request(owner=""))
        self.assertEqual(self.calls, [LEAD, LEAD])
        await self.turn([LEAD])
        from litellm.types.guardrails import PiiAction
        from litellm.exceptions import BlockedPiiEntityError
        with patch.dict(self.guard.pii_entities_config, {"NAME": PiiAction.BLOCK}):
            with self.assertRaises(BlockedPiiEntityError):
                await self.turn([LEAD])

    async def test_verified_reply_is_bound_to_parent_role_and_exact_content(self):
        from litellm.llms.openai.chat.guardrail_translation.handler import OpenAIChatCompletionsHandler
        from litellm import ModelResponse
        handler = OpenAIChatCompletionsHandler()
        async def send(pairs):
            data = self.request()
            data["messages"] = [dict(role=r, content=t) for r, t in pairs]
            await handler.process_input_messages(data, self.guard)
            return data
        first = await send([("user", LEAD)])
        reply = ModelResponse(choices=[{"index":0, "finish_reason":"stop",
                                        "message":{"role":"assistant", "content":"Ответ: <NAME_1>."}}])
        outgoing = configured_callbacks()[-1]
        result = await handler.process_output_response(reply, outgoing, request_data=first)
        visible = result.choices[0].message.content
        self.assertEqual(visible, f"Ответ: {LEAD}.")
        self.calls.clear()
        replay = await send([("user", LEAD), ("assistant", visible), ("user", "дальше")])
        self.assertEqual(self.calls, ["дальше"])
        self.assertEqual(replay["messages"][1]["content"], "Ответ: <NAME_1>.")
        for pairs in ([("user", LEAD), ("assistant", visible + "!")],
                      [("user", LEAD), ("user", visible)]):
            self.calls.clear()
            await send(pairs)
            self.assertIn(pairs[-1][1], self.calls)
        # A separately analyzed user message can now be reused as a detector
        # result. A fresh chat verifies branch isolation without that cache hit.
        original_chat = self.request
        with patch.object(self, "request", lambda: original_chat(chat="new-chat")):
            await send([("user", ENGINEER), ("assistant", visible)])
        self.assertIn(visible, self.calls)

    async def test_incomplete_stream_never_confirms_an_assistant_message(self):
        from litellm.llms.openai.chat.guardrail_translation.handler import OpenAIChatCompletionsHandler
        from litellm.types.utils import ModelResponseStream
        handler = OpenAIChatCompletionsHandler()
        data = self.request()
        data["messages"] = [{"role":"user", "content":"Готов?"}]
        await handler.process_input_messages(data, self.guard)

        async def unfinished():
            yield ModelResponseStream(choices=[{"index":0, "finish_reason":None,
                                                "delta":{"role":"assistant", "content":LEAD}}])

        async for _ in self.guard.async_post_call_streaming_iterator_hook(None, unfinished(), data):
            pass
        next_turn = self.request()
        next_turn["messages"] = [{"role":"user", "content":"Готов?"}, {"role":"assistant", "content":LEAD}]
        await handler.process_input_messages(next_turn, self.guard)
        self.assertIn(LEAD, self.calls)
        self.assertEqual(next_turn["messages"][-1]["content"], "<NAME_1>")

    async def test_next_turn_can_start_as_soon_as_sse_stop_is_visible(self):
        from litellm.llms.openai.chat.guardrail_translation.handler import OpenAIChatCompletionsHandler
        from litellm.types.utils import ModelResponseStream
        handler = OpenAIChatCompletionsHandler()
        data = self.request()
        data["messages"] = [{"role":"user", "content":"Готов?"}]
        await handler.process_input_messages(data, self.guard)

        async def complete():
            yield ModelResponseStream(choices=[{"index":0, "finish_reason":"stop",
                                                "delta":{"role":"assistant", "content":"Готов."}}])

        stream = self.guard.async_post_call_streaming_iterator_hook(None, complete(), data)
        try:
            event = await anext(stream)
            self.assertEqual(event.choices[0].finish_reason, "stop")
            next_turn = self.request()
            next_turn["messages"] = [{"role":"user", "content":"Готов?"}, {"role":"assistant", "content":"Готов."},
                                     {"role":"user", "content":"Продолжай."}]
            self.calls.clear()
            await handler.process_input_messages(next_turn, self.guard)
            self.assertEqual(self.calls, ["Продолжай."])
        finally:
            await stream.aclose()

    async def test_exact_operator_template_only_skips_system_ner(self):
        from litellm.llms.openai.chat.guardrail_translation.handler import OpenAIChatCompletionsHandler
        handler = OpenAIChatCompletionsHandler()
        template = "Отвечай кратко."
        with patch.dict(os.environ, {"PII_TRUSTED_SYSTEM_PROMPT": template}):
            data = self.request()
            data["messages"] = [{"role":"system","content":template}]
            await handler.process_input_messages(data, self.guard)
            self.assertEqual(self.calls, [])
            data = self.request()
            data["messages"] = [{"role":"user","content":template}]
            await handler.process_input_messages(data, self.guard)
            self.assertEqual(self.calls, [template])
            self.calls.clear()
            data = self.request()
            data["messages"] = [{"role":"system", "content":template + " Документ: " + LEAD}]
            await handler.process_input_messages(data, self.guard)
            self.assertEqual(self.calls, [template + " Документ: " + LEAD])
            self.assertIn("<NAME_1>", data["messages"][0]["content"])

    async def test_same_display_with_two_provider_originals_requires_analysis(self):
        from litellm.llms.openai.chat.guardrail_translation.handler import OpenAIChatCompletionsHandler
        from litellm import ModelResponse
        handler = OpenAIChatCompletionsHandler()
        shown = f"Ответ: {LEAD}."
        for raw in ("Ответ: <NAME_1>.", shown, shown):
            data = self.request()
            data["messages"] = [{"role":"user", "content":LEAD}]
            await handler.process_input_messages(data, self.guard)
            reply = ModelResponse(choices=[{"index":0, "finish_reason":"stop",
                                            "message":{"role":"assistant","content":raw}}])
            out = await handler.process_output_response(reply, self.guard, request_data=data)
            self.assertEqual(out.choices[0].message.content, shown)
        self.calls.clear()
        data = self.request()
        data["messages"] = [{"role":"user", "content":LEAD}, {"role":"assistant", "content":shown}]
        await handler.process_input_messages(data, self.guard)
        self.assertEqual(self.calls, [shown])
        self.assertEqual(data["messages"][-1]["content"], "Ответ: <NAME_1>.")

    async def test_different_provider_labels_for_the_same_spans_require_analysis(self):
        from dialog_cache import process_cache
        from dialog_presidio import _remember_reply
        from litellm.llms.openai.chat.guardrail_translation.handler import OpenAIChatCompletionsHandler
        handler = OpenAIChatCompletionsHandler()
        data = self.request()
        data["messages"] = [{"role": "user", "content": "Кто ответил?"}]
        await handler.process_input_messages(data, self.guard)
        receipt = data["metadata"]["pii_tokens"].reply_parent
        for label in ("<NAME_1>", "<NAME_2>"):
            _remember_reply(process_cache(), receipt, label, LEAD, {label: LEAD})
        next_turn = self.request()
        next_turn["messages"] = [{"role": "user", "content": "Кто ответил?"},
                                 {"role": "assistant", "content": LEAD}]
        self.calls.clear()
        await handler.process_input_messages(next_turn, self.guard)
        self.assertEqual(self.calls, [LEAD])
        self.assertEqual(next_turn["messages"][-1]["content"], "<NAME_1>")

    async def test_model_origin_does_not_authorize_an_identical_user_message(self):
        from litellm.llms.openai.chat.guardrail_translation.handler import OpenAIChatCompletionsHandler
        from litellm import ModelResponse
        handler = OpenAIChatCompletionsHandler()
        data = self.request()
        data["messages"] = [{"role":"user", "content":"Кто ответил?"}]
        await handler.process_input_messages(data, self.guard)
        reply = ModelResponse(choices=[{"index":0, "finish_reason":"stop",
                                        "message":{"role":"assistant", "content":LEAD}}])
        await handler.process_output_response(reply, self.guard, request_data=data)
        next_turn = self.request()
        next_turn["messages"] = [{"role":"user","content":"Кто ответил?"}, {"role":"assistant","content":LEAD},
                                 {"role":"user","content":LEAD}]
        self.calls.clear()
        await handler.process_input_messages(next_turn, self.guard)
        self.assertEqual(self.calls, [LEAD])
        self.assertEqual([m["content"] for m in next_turn["messages"]], ["Кто ответил?", LEAD, "<NAME_1>"])


class DialogTransport(unittest.IsolatedAsyncioTestCase):
    async def test_unmapped_routes_are_blocked_before_provider_dispatch(self):
        from fastapi import HTTPException
        from litellm.proxy.utils import ProxyLogging

        guard = configured_callbacks()[0]
        proxy = ProxyLogging(user_api_key_cache=None)
        # LiteLLM chooses between the native and generic hook on each dispatch.
        for restore, scan_output in ((True, False), (False, False), (False, True)):
            guard.output_parse_pii, guard.apply_to_output = restore, scan_output
            with self.subTest(restore=restore, scan_output=scan_output):
                with self.assertRaises(HTTPException) as error:
                    await proxy._execute_guardrail_hook(
                        guard, "pre_call", {"query": ENGINEER}, None, "future_inference_api")
                self.assertEqual(error.exception.status_code, 400)

    async def test_input_deadline_cancels_waiting_policy_before_inference(self):
        from fastapi import HTTPException
        from litellm.proxy.utils import unified_guardrail

        cancelled = asyncio.Event()

        async def stalled(*args):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        guard = configured_callbacks()[0]
        with patch.dict(os.environ, {"PII_INPUT_TIMEOUT_SECONDS": "0.05"}), \
                patch.object(unified_guardrail, "async_pre_call_hook", stalled):
            with self.assertRaises(HTTPException) as error:
                await asyncio.wait_for(guard.async_pre_call_hook(None, None, {}, "acompletion"), 5)
        self.assertEqual(error.exception.status_code, 504)
        self.assertTrue(cancelled.is_set())

    async def test_service_errors_reach_client_without_echoing_input(self):
        from aiohttp import web
        from fastapi import HTTPException

        async def service(request):
            return web.Response(status=int(request.match_info["status"]), text="private diagnostic",
                                headers={"X-PII-Error": reason} if reason else {})

        app = web.Application()
        app.router.add_post("/{status}/analyze", service)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        guard = configured_callbacks()[0]
        self.addAsyncCleanup(guard._close_http_session)
        for status, expected, reason, hint in (
            (503, 503, "busy", "занят"),
            (503, 503, "queue_timeout", "ожидания"),
            (503, 503, "not_ready", "запускается"),
            (503, 503, "private unknown", "недоступен"),
            (503, 503, None, "недоступен"),
            (500, 503, "busy", "недоступен"),
            (504, 504, None, "время"),
            (413, 413, None, "велик"),
        ):
            with self.subTest(status=status, reason=reason):
                guard.presidio_analyzer_api_base = f"http://127.0.0.1:{runner.addresses[0][1]}/{status}/"
                with self.assertRaises(HTTPException) as error:
                    await guard.apply_guardrail({"texts": ["private"]}, {}, "request")
                self.assertEqual(error.exception.status_code, expected)
                self.assertIn(hint, error.exception.detail)
                self.assertNotIn("private", str(error.exception.detail))

    async def test_unavailable_analyzer_fails_closed_during_dns(self):
        import aiohttp
        from fastapi import HTTPException

        class StalledResolver(aiohttp.abc.AbstractResolver):
            async def resolve(self, *args, **kwargs):
                await asyncio.sleep(30)
                return []

            async def close(self):
                pass

        guard = configured_callbacks()[0]
        guard._http_session = aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=StalledResolver()))
        self.addAsyncCleanup(guard._close_http_session)
        guard.presidio_analyzer_api_base = "http://offline.test/"
        with self.assertRaises(HTTPException) as error:
            await asyncio.wait_for(guard.apply_guardrail({"texts": ["private"]}, {}, "request"), timeout=4.5)
        self.assertEqual(error.exception.status_code, 503)

    async def test_connected_analyzer_has_time_to_finish(self):
        from aiohttp import web
        from fastapi import HTTPException
        async def service(request):
            await asyncio.sleep(2.3)
            return web.json_response([])
        app = web.Application()
        app.router.add_post("/analyze", service)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        guard = configured_callbacks()[0]
        self.addAsyncCleanup(guard._close_http_session)
        guard.presidio_analyzer_api_base = f"http://127.0.0.1:{runner.addresses[0][1]}/"
        result = await guard.apply_guardrail({"texts": ["документ"]}, {}, "request")
        self.assertEqual(result["texts"], ["документ"])
        with patch.object(guard, "timeout", 0.1), self.assertRaises(HTTPException) as error:
            await guard.apply_guardrail({"texts": ["следующий документ"]}, {}, "request")
        self.assertEqual(error.exception.status_code, 504)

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
            callback.presidio_analyzer_api_base = callback.presidio_anonymizer_api_base = url.rstrip("/") + "/"
            if callback.should_run_guardrail(data=data, event_type=GuardrailEventHooks.pre_call):
                inputs = await callback.apply_guardrail(inputs, data, "request")
        masked, = inputs["texts"]
        assert masked.startswith(prefix) and masked.endswith(suffix)
        assert re.fullmatch(r"<EMAIL_\d+>", masked[len(prefix):-len(suffix)])
        for callback in callbacks:
            if callback.should_run_guardrail(data=data, event_type=GuardrailEventHooks.post_call):
                inputs = await callback.apply_guardrail(inputs, data, "response")
        assert inputs["texts"] == [document]
        source = (f"Руководитель проекта — {LEAD}. Позвоните Петрову по тел. +7 914 123-45-67 "
                  f"или Сидоровой на a.sidorova@example.ru. Исполнитель — {ENGINEER}.")
        data = {"model": "echo", "metadata": {"user_api_key": "test-key"}, "proxy_server_request": {
            "headers": {"x-openwebui-user-id": "fixture", "x-openwebui-chat-id": "issue6-live"}}}
        inputs = {"texts": [source]}
        for callback in callbacks:
            if callback.should_run_guardrail(data=data, event_type=GuardrailEventHooks.pre_call):
                inputs = await callback.apply_guardrail(inputs, data, "request")
        masked, = inputs["texts"]
        for original in (*ENGINEER.split(), *LEAD.split(), "Петрову", "Сидоровой", "914", "a.sidorova@example.ru"):
            assert not re.search(r"\b" + re.escape(original) + r"\b", masked), (original, masked)
        for callback in callbacks:
            if callback.should_run_guardrail(data=data, event_type=GuardrailEventHooks.post_call):
                inputs = await callback.apply_guardrail(inputs, data, "response")
        assert inputs["texts"] == [source]
        # A feminine nominative can also be the genitive of a masculine full name.
        source = "Здравствуйте! Я Сергей Белов, со мной жена - Валентина Белова. Представьте нас гостям."
        data = {"model": "echo"}
        inputs = {"texts": [source]}
        for callback in callbacks:
            if callback.should_run_guardrail(data=data, event_type=GuardrailEventHooks.pre_call):
                inputs = await callback.apply_guardrail(inputs, data, "request")
        masked, = inputs["texts"]
        pair = re.fullmatch(r"Здравствуйте! Я (.+?), со мной жена - (.+?)\. Представьте нас гостям\.", masked)
        assert pair and pair[1] != pair[2], masked
        assert all(re.fullmatch(r"[А-ЯЁ][а-яё]+ [А-ЯЁ][а-яё]+", name) for name in pair.groups()), masked
        assert all(original not in masked for original in ("Сергей", "Валентина", "Белов"))
        inputs = {"texts": [f"Гости: {pair[2]} и {pair[1]}."]}
        for callback in callbacks:
            if callback.should_run_guardrail(data=data, event_type=GuardrailEventHooks.post_call):
                inputs = await callback.apply_guardrail(inputs, data, "response")
        assert inputs["texts"] == ["Гости: Валентина Белова и Сергей Белов."]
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
