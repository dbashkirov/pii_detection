"""Exercise consecutive authenticated Chat Completions through an isolated LiteLLM proxy."""
import copy
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import yaml


NAME = "Анна Петрова"
LETTER = ("Напиши письмо от имени начальника отдела кадров Сидоровой Анны Викторовны "
          "сотруднику Петрову Ивану Сергеевичу. Обратись к нему по имени-отчеству.")
COUPLE = "Здравствуйте! Я Сергей Белов. В списке гостей также Валентина Белова. Представьте нас гостям."


def provider_letter(text):
    """A fixed model reply in a *different* case and word order."""
    import pymorphy3
    morph = pymorphy3.MorphAnalyzer()
    def nominative(phrase, gender, case):
        result = []
        for word, role in zip(phrase.split(), ("Surn", "Name", "Patr"), strict=True):
            parse = next(p for p in morph.parse(word) if role in p.tag and p.tag.gender == gender
                         and p.tag.case == case)
            result.append(parse.inflect({"nomn", "sing"}).word.capitalize())
        return result
    sender, recipient = text.split("отдела кадров ")[1].split(".")[0].split(" сотруднику ")
    assert not any(word in text for word in ("Петрову", "Ивану", "Сергеевичу", "Сидоровой", "Анны", "Викторовны"))
    s = nominative(sender, "femn", "gent")
    r = nominative(recipient, "masc", "datv")
    return "Уважаемый " + " ".join(r[1:]) + "!\nС уважением, " + " ".join(s[1:] + s[:1]) + "."


def check_marker_hints(turn, provider, encode_task):
    for existing in ([], [{"role": "system", "content": "Отвечай кратко."}],
                     [{"role": "developer", "content": [{"type": "text", "text": "Отвечай кратко."}]}]):
        answer = turn([*existing, {"role": "user", "content": COUPLE}], "restaurant")
        assert len(provider[-1]) == 2, provider[-1]
        system, user = provider[-1]
        hint = system["content"]
        if isinstance(hint, list):
            assert hint[:-1] == existing[0]["content"]
            hint = hint[-1]["text"]
        elif existing and isinstance(existing[0]["content"], str):
            assert system["content"].startswith(existing[0]["content"])
        elif existing:
            assert hint.startswith(existing[0]["content"][0]["text"])
        # The OpenAI adapter can normalize a developer instruction to system.
        assert system["role"] in ("system", "developer"), system
        assert "метк" in hint.lower(), system
        assert user["role"] == "user" and re.search(r"<NAME_\d+>", user["content"])
        assert all(part not in user["content"] for part in ("Сергей", "Валентина", "Белов"))
        assert answer == "Принято: " + COUPLE + ".", answer
    literal = "Пример разметки <NAME_1>"
    turn([{"role": "user", "content": literal}], "literal-marker")
    assert provider[-1] == [{"role": "user", "content": literal}]
    for last, expect_hint in ((COUPLE, True), (literal, False)):
        task = encode_task("sk-local-fixture", "user-a", "tasks-with-markers", "demo",
                           [{"role": "user", "content": COUPLE}, {"role": "user", "content": last}],
                           "Заголовок: {{MESSAGES:END:1}}")
        turn([{"role": "user", "content": task}], "tasks-with-markers", model="demo-task")
        assert any(m["role"] == "system" for m in provider[-1]) == expect_hint, provider[-1]


def check_live_acceptance(turn, provider):
    family = ("Здравствуйте! Я Сергей Белов. Меня и мою жену - Валентину Белову "
              "пригласили на ужин. Как нас представить?")
    for streaming in (False, True):
        answer = turn([{"role": "user", "content": family}], "acceptance", streaming)
        message, = provider[-1]
        assert message["role"] == "user"
        assert all(word not in message["content"] for word in ("Сергей", "Валентин", "Белов", "<")), message
        assert answer == "Принято: " + family + "."
    args = {"people": [{"email": "visitor@example.org"}], "floor": 3}
    turn([{"role": "user", "content": "Заполни заявку."},
          {"role": "assistant", "content": None, "tool_calls": [{"id": "test", "type": "function",
           "function": {"name": "save", "arguments": json.dumps(args)}}]},
          {"role": "tool", "tool_call_id": "test", "content": "OK"}], "acceptance-tool")
    call = next(m for m in provider[-1] if m.get("tool_calls"))["tool_calls"][0]
    sent = json.loads(call["function"]["arguments"])
    assert re.fullmatch(r"<EMAIL_\d+>", sent["people"][0]["email"]) and sent["floor"] == 3, sent
    before = len(provider)
    try:
        turn([{"role": "user", "content": "CVV: 073."}], "acceptance-block")
    except HTTPError as exc:
        assert 400 <= exc.code < 500
    else:
        raise AssertionError("Blocked payment credential reached the provider")
    assert len(provider) == before
    print("Real gateway, detector, tool history and BLOCK policy passed.", flush=True)


def check_new_work_budget(turn, provider, checks):
    blocks = [{"role": "user", "content": ch * 2200} for ch in ("а", "б")]
    sent = len(provider)
    try:
        turn(blocks, "new-work-budget")
    except HTTPError as exc:
        assert exc.code == 413
    else:
        raise AssertionError("Cold-work limit did not stop inference")
    assert len(provider) == sent
    for block in blocks:
        turn([block], "new-work-budget")
    checks.clear()
    turn(blocks, "new-work-budget")
    assert not checks


def check_tool_history(turn, provider):
    args = {"people": [NAME], "floor": 3, "confirmed": True}
    conversation = [{"role": "user", "content": "Заполни заявку."},
                    {"role": "assistant", "content": None, "tool_calls": [
                        {"id": "test-call", "type": "function", "function": {
                            "name": "save", "arguments": json.dumps(args)}}]},
                    {"role": "tool", "tool_call_id": "test-call", "content": "OK"}]
    turn(conversation, "tool-history")
    call, = provider[-1][1]["tool_calls"]
    protected = json.loads(call["function"]["arguments"])
    assert protected["people"] != [NAME] and "Петрова" not in str(protected), protected
    assert protected["floor"] == 3 and protected["confirmed"] is True
    assert call["id"] == "test-call" and call["function"]["name"] == "save"
    turn([{"role": "user", "content": NAME}], "tool-literal")
    alias = provider[-1][0]["content"]
    collision = copy.deepcopy(conversation)
    collision[0]["content"] = NAME
    collision[1]["tool_calls"][0]["function"]["arguments"] = json.dumps({"literal": alias})
    turn(collision, "tool-literal")
    sent_name = next(m["content"] for m in provider[-1] if m["role"] == "user")
    assert sent_name != alias, "A literal in tool history became another person's alias"
    sent = len(provider)
    for invalid in ("{", '{"floor":3,"floor":4}', json.dumps({NAME: 123})):
        conversation[1]["tool_calls"][0]["function"]["arguments"] = invalid
        try:
            turn(conversation, "invalid-tool-history")
        except HTTPError as exc:
            assert exc.code == 400
        else:
            raise AssertionError("Invalid or changed schema reached the provider")
        assert len(provider) == sent


def check_unsupported_text_route(gateway, embeddings, allow):
    headers = {"Authorization": "Bearer sk-local-fixture", "Content-Type": "application/json"}
    if not allow:
        for path, body in (
            ("/v1/search", {"query": NAME, "search_tool_name": "demo"}),
            ("/v1/vector_stores/vs_demo/search", {"query": NAME}),
        ):
            request = Request(gateway + path, data=json.dumps(body).encode(), headers=headers)
            try:
                urlopen(request, timeout=15)
            except HTTPError as exc:
                error = exc.read()
                assert exc.code == 400 and b"Chat Completions" in error, (path, exc.code, error)
            else:
                raise AssertionError(f"Unprotected search request: {path}")
    req = Request(gateway + "/v1/embeddings", data=json.dumps({
        "model": "demo", "input": [NAME], "encoding_format": "float"}).encode(),
                  headers=headers)
    if allow:
        with urlopen(req, timeout=15) as reply:
            assert json.load(reply)["data"][0]["embedding"] == [0.25, 0.75]
        assert embeddings == [[NAME]]
        return
    try:
        urlopen(req, timeout=15)
    except HTTPError as exc:
        assert exc.code == 400 and b"Chat Completions" in exc.read()
    else:
        raise AssertionError("Unsupported text route reached the provider")
    assert not embeddings


def run(config_path, allow_unsupported=False):
    checks, masks, provider = [], [], []
    embeddings = []
    class Services(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path in ("/analyze", "/anonymize") and os.getenv("PII_LIVE_ANALYZER"):
                (checks if self.path == "/analyze" else masks).append(data["text"])
                req = Request(os.environ["PII_LIVE_ANALYZER"].rstrip("/") + self.path,
                              data=json.dumps(data).encode(), headers={"Content-Type": "application/json"})
                with urlopen(req, timeout=30) as reply:
                    value = json.load(reply)
            elif self.path == "/v1/embeddings":
                embeddings.append(data["input"])
                value = dict(object="list", model="demo", usage=dict(prompt_tokens=1, total_tokens=1),
                             data=[dict(object="embedding", index=0, embedding=[0.25, 0.75])])
            elif self.path == "/analyze":
                text = data["text"]
                if text == "queue-full":
                    self.send_response(503)
                    self.send_header("X-PII-Error", "busy")
                    self.end_headers()
                    self.wfile.write(b"internal diagnostic")
                    return
                checks.append(text)
                value = []
                for target in (NAME, "Сидоровой Анны Викторовны", "Петрову Ивану Сергеевичу",
                               "Сергей Белов", "Валентина Белова"):
                    pos = text.find(target)
                    if pos >= 0:
                        value.append(dict(entity_type="NAME", start=pos, end=pos + len(target), score=1))
            elif self.path == "/anonymize":
                masks.append(data["text"])
                value = {"text": data["text"].replace(NAME, "<NAME>"), "items": []}
            else:
                # The WebUI identity headers are scoped to the guardrail proxy.
                assert not any(name.lower().startswith("x-openwebui-") for name in self.headers)
                payload_text = json.dumps(data, ensure_ascii=False)
                assert "pii-webui-task/v1" not in payload_text and '"task_body"' not in payload_text
                outbound_options = json.dumps({k: v for k, v in data.items() if k != "messages"}, ensure_ascii=False)
                assert not any(word in outbound_options for word in ("Петрова", "Анна", '"pii_tokens"'))
                provider.append(data["messages"])
                prompt = next(m["content"] for m in data["messages"] if m["role"] == "user")
                answer = provider_letter(prompt) if prompt.startswith("Напиши письмо") else "Принято: " + prompt + "."
                if prompt.startswith("Проверь поля"):
                    response_message = dict(role="assistant", content=None, reasoning_content=prompt)
                    if "инструмента" in prompt:
                        response_message["tool_calls"] = [dict(id="tool1", type="function", function=dict(
                            name="save", arguments=json.dumps({"person": prompt}, ensure_ascii=False)))]
                    value = dict(id="chatcmpl-fields", object="chat.completion", created=1, model="demo",
                                 choices=[dict(index=0, finish_reason="stop", message=response_message)])
                elif data.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    split = answer.index("<PN_") + 12 if "<PN_" in answer else len(answer) // 2
                    for part, end in [(answer[:split], None), (answer[split:], None), ("", "stop")]:
                        chunk = dict(id="chatcmpl-demo", object="chat.completion.chunk", created=1,
                                     model="demo", choices=[dict(index=0, finish_reason=end,
                                     delta=dict(role="assistant", content=part))])
                        self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                else:
                    value = dict(id="chatcmpl-demo", object="chat.completion", created=1, model="demo",
                                 choices=[dict(index=0, finish_reason="stop",
                                               message=dict(role="assistant", content=answer))])
            body = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    upstream = ThreadingHTTPServer(("127.0.0.1", 0), Services)
    threading.Thread(target=upstream.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{upstream.server_port}"
    with tempfile.TemporaryDirectory() as work, socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = 4000 if os.getenv("PII_TEST_WEBUI") else sock.getsockname()[1]
        sock.close()
        gateway = f"http://127.0.0.1:{port}"
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config["general_settings"] = {"master_key": "sk-local-fixture"}
        config["model_list"] = [{"model_name": "demo", "litellm_params": {
            "model":"openai/demo", "api_key":"sk-fixture", "api_base": base + "/v1"}}]
        config["model_list"].append(dict(config["model_list"][0], model_name="demo-task"))
        params = config["guardrails"][0]["litellm_params"]
        if allow_unsupported:
            params["pii_unsupported_call_types"] = "allow"
        params.update(presidio_analyzer_api_base=base, presidio_anonymizer_api_base=base)
        if os.getenv("PII_ACCEPTANCE_ONLY"):
            assert os.getenv("PII_LIVE_ANALYZER"), "Acceptance requires the actual PII service"
            params["pii_entities_config"]["CVC"] = "BLOCK"
        settings = Path(work) / "config.yaml"
        settings.write_text(yaml.safe_dump(config))
        for module in ("dialog_presidio.py", "dialog_cache.py", "dialog_names.py", "dialog_tasks.py"):
            shutil.copyfile(config_path.parent / module, Path(work) / module)
        env = dict(os.environ, LITELLM_LOCAL_MODEL_COST_MAP="True",
                   PYTHONPATH=str(config_path.parent) + os.pathsep + os.getenv("PYTHONPATH", ""))
        env.pop("DATABASE_URL", None)
        env.pop("DIRECT_URL", None)
        env["LITELLM_MASTER_KEY"] = "sk-local-fixture"
        env["PII_NAME_REGISTRY"] = str(Path(work) / "assignments.sqlite")
        env["PII_MAX_NEW_CHARS"] = "4096"
        env["PYTHONUNBUFFERED"] = "1"
        log = Path(work) / "gateway.log"
        with log.open("w") as stream:
            process = subprocess.Popen(["litellm", "--config", str(settings), "--port", str(port)],
                                       env=env, stdout=stream, stderr=subprocess.STDOUT)
        try:
            problem = None
            for _ in range(360):
                try:
                    health = Request(gateway + "/health/liveliness", headers={"Authorization":"Bearer sk-local-fixture"})
                    with urlopen(health, timeout=1):
                        break
                except OSError as exc:
                    problem = exc
                    if process.poll() is not None:
                        raise RuntimeError(log.read_text()[-2500:])
                    time.sleep(0.25)
            else:
                raise RuntimeError(f"proxy startup timed out ({problem}): " + log.read_text()[-2500:])
            def turn(messages, chat, streaming=False, model="demo"):
                request = Request(gateway + "/v1/chat/completions",
                                  data=json.dumps(dict(model=model, messages=messages, stream=streaming)).encode(),
                                  headers={"Content-Type":"application/json","Authorization":"Bearer sk-local-fixture",
                                           "X-OpenWebUI-User-Id":"user-a","X-OpenWebUI-Chat-Id":chat,
                                           "X-OpenWebUI-User-Email":"fixture@example.org"})
                with urlopen(request, timeout=30) as reply:
                    if streaming:
                        pieces = []
                        for line in reply:
                            if line.startswith(b"data: ") and line.strip() != b"data: [DONE]":
                                choices = json.loads(line[6:])["choices"]
                                if choices:
                                    pieces.append(choices[0]["delta"].get("content") or "")
                        return "".join(pieces)
                    return json.load(reply)["choices"][0]["message"]["content"]
            if os.getenv("PII_ACCEPTANCE_ONLY"):
                return check_live_acceptance(turn, provider)
            check_unsupported_text_route(gateway, embeddings, allow_unsupported)
            assert not checks and not masks
            if allow_unsupported:
                turn([{"role": "user", "content": NAME}], "chat-with-allow")
                assert checks == [NAME] and NAME not in provider[-1][0]["content"]
                return
            if not os.getenv("PII_LIVE_ANALYZER"):
                try:
                    turn([{"role": "user", "content": "queue-full"}], "busy")
                except HTTPError as exc:
                    error = json.load(exc)["error"]["message"]
                    assert exc.code == 503 and "занят" in error and "internal diagnostic" not in error, error
                else:
                    raise AssertionError("Overloaded PII service did not stop inference")
                assert not provider
            sys.path.insert(0, str(config_path.parent))
            from dialog_tasks import encode_task
            check_new_work_budget(turn, provider, checks)
            check_tool_history(turn, provider)
            check_marker_hints(turn, provider, encode_task)
            for kind in ("рассуждения", "инструмента"):
                prompt = "Проверь поля " + kind + " для " + NAME
                req = Request(gateway + "/v1/chat/completions",
                              data=json.dumps(dict(model="demo", messages=[dict(role="user", content=prompt)])).encode(),
                              headers={"Content-Type": "application/json", "Authorization": "Bearer sk-local-fixture"})
                with urlopen(req, timeout=30) as reply:
                    message = json.load(reply)["choices"][0]["message"]
                assert NAME not in provider[-1][0]["content"]
                assert message["reasoning_content"] == prompt, message
                if kind == "инструмента":
                    fn = message["tool_calls"][0]["function"]
                    assert fn["name"] == "save" and json.loads(fn["arguments"]) == {"person": prompt}
            prefix, suffix = "начало шаблона документа ", " конец шаблона документа"
            edits = [prefix + str(i) + NAME + suffix for i in range(5)]
            checks.clear()
            masked = []
            for text in edits:
                turn([{"role": "user", "content": text}], "document-edits")
                sent = provider[-1][0]["content"]
                assert NAME not in sent
                masked.append(sent)
            assert checks == edits, checks
            checks.clear()
            for text, expected in zip(edits, masked, strict=True):
                turn([{"role": "user", "content": text}], "document-edits")
                assert provider[-1][0]["content"] == expected
            assert not checks, checks
            print("Five document edits replayed without analyzer calls.", flush=True)

            for streaming in (False, True):
                chat = "chat-stream" if streaming else "chat-sync"
                messages = [{"role":"user", "content":NAME}]
                answer = turn(messages, chat, streaming)
                alias = provider[-1][0]["content"]
                assert alias != NAME and "<" not in alias and len(alias.split()) == 2, alias
                assert answer == "Принято: Анна Петрова.", answer
                messages += [{"role":"assistant", "content":answer},{"role":"user", "content":"Продолжи"}]
                checks.clear()
                masks.clear()
                turn(copy.deepcopy(messages), chat)
                assert checks == ["Продолжи"], (chat, checks)
                assert masks == [], masks
                assert [m["content"] for m in provider[-1]] == [alias, "Принято: " + alias + ".", "Продолжи"]
                for task in ("title_generation", "tags_generation", "follow_up_generation"):
                    template = task + " {{MESSAGES:END:1}}"
                    encoded = encode_task("sk-local-fixture", "user-a", chat, "demo",
                                          messages[:2], template)
                    checks.clear()
                    result = turn([{"role": "user", "content": encoded}], chat, model="demo-task")
                    assert provider[-1] == [{"role": "user", "content":
                        task + " ASSISTANT: Принято: " + alias + "."}], provider[-1]
                    assert checks == [template], checks
                    assert NAME in result
                # Receipt evicted or user edited the visible assistant quote. Only the
                # isolated surname survives the task window; stub NER misses it.
                quote = {"role": "assistant", "content": "Впиши `Петрова` в анкету."}
                encoded = encode_task("sk-local-fixture", "user-a", chat, "demo", [messages[0], quote], template)
                turn([{"role": "user", "content": encoded}], chat, model="demo-task")
                assert "Петрова" not in provider[-1][0]["content"], provider[-1]
                if ui := os.getenv("PII_TEST_WEBUI"):
                    branch = [messages[0], *[{"role":"user", "content":"Готово."}] * 6, quote]
                    for route in ("title", "tags", "follow_up", "queries", "image_prompt"):
                        body = dict(model="demo", messages=branch, chat_id=chat, type="web_search")
                        req = Request(ui + "/" + route + "/completions", data=json.dumps(body).encode(),
                                      headers={"Content-Type": "application/json"})
                        with urlopen(req, timeout=30) as reply:
                            result = json.load(reply)
                        prompt = provider[-1][0]["content"]
                        assert quote["content"] in result["choices"][0]["message"]["content"], (route, result)
                        assert "Петрова" not in prompt and alias.split()[1] in prompt, route
                        assert NAME not in prompt and "pii-webui-task" not in prompt
                        print(f"WebUI {route}: selected history protected before inference", flush=True)
                    for route in ("auto", "emoji", "moa"):
                        body = dict(model="demo", messages=branch, chat_id=chat,
                                    prompt="Черновик: " + NAME, responses=[quote["content"]])
                        req = Request(ui + "/" + route + "/completions", data=json.dumps(body).encode(),
                                      headers={"Content-Type": "application/json"})
                        with urlopen(req, timeout=30) as reply:
                            result = json.load(reply)
                        prompt = provider[-1][0]["content"]
                        assert NAME not in prompt and "Петрова" not in prompt, route
                        assert NAME in result["choices"][0]["message"]["content"], (route, result)
                        print(f"WebUI {route}: prompt and isolated blocks round-trip", flush=True)
                    body["stream"] = True
                    req = Request(ui + "/moa/completions", data=json.dumps(body).encode(),
                                  headers={"Content-Type": "application/json"})
                    with urlopen(req, timeout=30) as reply:
                        events = [json.loads(line[6:]) for line in reply if
                                  line.startswith(b"data: ") and line.strip() != b"data: [DONE]"]
                    visible = "".join(c["delta"].get("content") or "" for e in events for c in e["choices"])
                    assert NAME in visible and NAME not in provider[-1][0]["content"]
                    assert any(c.get("finish_reason") == "stop" for e in events for c in e["choices"])
                print(f"{chat}: only the new user block reached the analyzer.", flush=True)
                collision = [{"role": "user", "content": NAME},
                             {"role": "user", "content": "Буквальный пример — " + alias}]
                answer = turn(collision, chat, streaming)
                assert "<PN_" in next(m["content"] for m in provider[-1] if m["role"] == "user"), provider[-1]
                assert answer == "Принято: Анна Петрова.", answer
                answer = turn([{"role": "user", "content": LETTER}], chat + "-letter", streaming)
                assert answer == "Уважаемый Иван Сергеевич!\nС уважением, Анна Викторовна Сидорова.", answer
                print(f"{chat}: issue #3 letter restored in nominative.", flush=True)
        finally:
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            upstream.shutdown()
            upstream.server_close()


if __name__ == "__main__":
    config_path = Path(sys.argv[1]).resolve()
    run(config_path)
    if not os.getenv("PII_ACCEPTANCE_ONLY") and not os.getenv("PII_TEST_WEBUI"):
        run(config_path, allow_unsupported=True)
