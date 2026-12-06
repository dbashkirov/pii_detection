"""Exercise consecutive authenticated Chat Completions through an isolated LiteLLM proxy."""
import copy
import json
import os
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

import yaml


NAME = "Анна Петрова"
LETTER = ("Напиши письмо от имени начальника отдела кадров Сидоровой Анны Викторовны "
          "сотруднику Петрову Ивану Сергеевичу. Обратись к нему по имени-отчеству.")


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


def run(config_path):
    checks, masks, provider = [], [], []
    class Services(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/analyze":
                text = data["text"]
                checks.append(text)
                if os.getenv("PII_LIVE_ANALYZER"):
                    req = Request(os.environ["PII_LIVE_ANALYZER"].rstrip("/") + "/analyze",
                                  data=json.dumps(data).encode(), headers={"Content-Type":"application/json"})
                    with urlopen(req, timeout=30) as reply:
                        value = json.load(reply)
                else:
                    value = []
                    for target in (NAME, "Сидоровой Анны Викторовны", "Петрову Ивану Сергеевичу"):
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
                prompt = data["messages"][0]["content"]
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
        params.update(presidio_analyzer_api_base=base, presidio_anonymizer_api_base=base)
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
                sys.path.insert(0, str(config_path.parent))
                from dialog_tasks import encode_task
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
                assert "<PN_" in provider[-1][0]["content"], provider[-1]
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
    run(Path(sys.argv[1]).resolve())
