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
                pos = text.find(NAME)
                value = [] if pos < 0 else [dict(entity_type="NAME", start=pos, end=pos + len(NAME), score=1)]
            elif self.path == "/anonymize":
                masks.append(data["text"])
                value = {"text": data["text"].replace(NAME, "<NAME>"), "items": []}
            else:
                # The WebUI identity headers are scoped to the guardrail proxy.
                assert not any(name.lower().startswith("x-openwebui-") for name in self.headers)
                provider.append(data["messages"])
                if data.get("stream"):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.end_headers()
                    for part, end in [("Принято: <NA", None), ("ME_1>.", None), ("", "stop")]:
                        chunk = dict(id="chatcmpl-demo", object="chat.completion.chunk", created=1,
                                     model="demo", choices=[dict(index=0, finish_reason=end,
                                     delta=dict(role="assistant", content=part))])
                        self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                    self.wfile.write(b"data: [DONE]\n\n")
                    return
                value = dict(id="chatcmpl-demo", object="chat.completion", created=1, model="demo",
                             choices=[dict(index=0, finish_reason="stop",
                                           message=dict(role="assistant", content="Принято: <NAME_1>."))])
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
        port = sock.getsockname()[1]
        sock.close()
        gateway = f"http://127.0.0.1:{port}"
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config["general_settings"] = {"master_key": "sk-local-fixture"}
        config["model_list"] = [{"model_name": "demo", "litellm_params": {
            "model":"openai/demo", "api_key":"sk-fixture", "api_base": base + "/v1"}}]
        params = config["guardrails"][0]["litellm_params"]
        params.update(presidio_analyzer_api_base=base, presidio_anonymizer_api_base=base)
        settings = Path(work) / "config.yaml"
        settings.write_text(yaml.safe_dump(config))
        for module in ("dialog_presidio.py", "dialog_cache.py"):
            shutil.copyfile(config_path.parent / module, Path(work) / module)
        env = dict(os.environ, LITELLM_LOCAL_MODEL_COST_MAP="True",
                   PYTHONPATH=str(config_path.parent) + os.pathsep + os.getenv("PYTHONPATH", ""))
        env.pop("DATABASE_URL", None)
        env.pop("DIRECT_URL", None)
        env["LITELLM_MASTER_KEY"] = "sk-local-fixture"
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
            def turn(messages, chat, streaming=False):
                request = Request(gateway + "/v1/chat/completions",
                                  data=json.dumps(dict(model="demo", messages=messages, stream=streaming)).encode(),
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
            for streaming in (False, True):
                chat = "chat-stream" if streaming else "chat-sync"
                messages = [{"role":"user", "content":NAME}]
                answer = turn(messages, chat, streaming)
                assert answer == "Принято: Анна Петрова.", answer
                messages += [{"role":"assistant", "content":answer},{"role":"user", "content":"Продолжи"}]
                checks.clear()
                masks.clear()
                turn(copy.deepcopy(messages), chat)
                assert checks == ["Продолжи"], (chat, checks)
                assert masks == [], masks
                assert [m["content"] for m in provider[-1]] == ["<NAME_1>", "Принято: <NAME_1>.", "Продолжи"]
                print(f"{chat}: only the new user block reached the analyzer.", flush=True)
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
