"""Exercise file routes on an actual authenticated LiteLLM server with a local provider."""
import base64
import json
from io import BytesIO
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import yaml


EMAIL = "name@example.org"
OTHER = "report@example.org"
TOKEN = "ghp_" + "Z" * 36
NAME = "Петров Иван Сергеевич"
KEY = "sk-local-files"
calls = []
analyses = []


def part(text, filename="contacts.txt"):
    return {"filename": filename, "file_data": "data:text/plain;base64," +
            base64.b64encode(text.encode()).decode()}


def fixtures(text):
    """Generate genuine binaries with each format's public writer."""
    sys.path.insert(0, "/opt/file-deps")
    import docx
    import pptx
    import openpyxl
    from reportlab.pdfgen.canvas import Canvas
    word = docx.Document()
    word.add_paragraph(text)
    deck = pptx.Presentation()
    deck.slides.add_slide(deck.slide_layouts[6]).shapes.add_textbox(0, 0, 4000000, 500000).text = text
    book = openpyxl.Workbook()
    book.active["A1"] = text
    pdf = BytesIO()
    canvas = Canvas(pdf)
    canvas.drawString(60, 700, text)
    canvas.save()
    files = {"pdf":pdf.getvalue(), "md":("* " + text).encode(), "txt":text.encode(),
             "csv":("contact\r\n" + text).encode(), "py":('v = "' + text + '"').encode()}
    for ext, doc in (("docx", word), ("pptx", deck), ("xlsx", book)):
        stream = BytesIO()
        doc.save(stream)
        files[ext] = stream.getvalue()
    return {ext: dict(filename="input."+ext, file_data=base64.b64encode(raw).decode())
            for ext, raw in files.items()}


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, value):
        raw = json.dumps(value).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path not in ("/v1/files/file-result/content", "/v1/containers/cntr_1/files/cfile_1/content"):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Disposition", 'attachment; filename="result.txt"')
        self.end_headers()
        self.wfile.write(OTHER.encode())

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.path == "/analyze":
            text = data["text"]
            analyses.append(text)
            if live := os.getenv("PII_LIVE_ANALYZER"):
                return self.send(httpx.post(live + "/analyze", json=data, timeout=30).raise_for_status().json())
            import re
            return self.send([dict(entity_type=kind, start=m.start(), end=m.end(), score=1)
                              for word, kind in ((EMAIL, "EMAIL"), (OTHER, "EMAIL"), (TOKEN, "TOKEN"), (NAME, "NAME"))
                              for m in re.finditer(re.escape(word), text)])
        if self.path == "/anonymize":
            return self.send({"text": "masked", "items": []})
        calls.append(data)
        raw = json.dumps(data)
        if self.path.endswith("/responses"):
            part_out = dict(type="output_text", text="Done", annotations=[])
            if "make-export" in raw or "make-blocked" in raw:
                part_out = {"type":"output_file", **part(TOKEN if "make-blocked" in raw else OTHER)}
            if "make-artifact" in raw:
                part_out["annotations"] = [dict(type="container_file_citation", container_id="cntr_1",
                    file_id="cfile_1", filename="report.txt", start_index=0, end_index=4)]
            return self.send(dict(id="resp_1", object="response", created_at=1, model="demo", status="completed",
                                  output=[dict(id="msg_1", type="message", role="assistant", status="completed",
                                               content=[part_out])]))
        msg = dict(role="assistant", content="OK")
        self.send(dict(id="chatcmpl-demo", object="chat.completion", created=1, model="demo",
                       choices=[dict(index=0, finish_reason="stop", message=msg)]))


def check(client):
    def chat(file, status=200, prompt="read"):
        sent = len(calls)
        res = client.post("/v1/chat/completions", json=dict(model="demo", messages=[dict(
            role="user", content=[dict(type="text", text=prompt), dict(type="file", file=file)])]))
        assert res.status_code == status, (status, res.status_code, res.text[:600])
        assert len(calls) == sent + (status == 200)
        return res.json()

    def upload(text):
        return client.post("/v1/files", files={"file": ("contacts.txt", text.encode(), "text/plain")},
                           data={"purpose": "user_data"})

    assert client.post("/v1/files", headers={"Authorization": "Bearer sk-bad"},
                       files={"file": ("a.txt", b"private")}, data={"purpose":"user_data"}).status_code in (401, 403)
    result = upload(EMAIL)
    assert result.status_code == 200, (result.status_code, result.text[:600])
    fid = result.json()["id"]
    assert not calls and analyses.count(EMAIL) == 1
    print("Upload checked locally", flush=True)
    for file in [{"file_id": fid}, part(EMAIL), {"file_id": fid}]:
        chat(file)
        sent = json.dumps(calls[-1], ensure_ascii=False)
        assert EMAIL not in sent and fid not in sent and "<EMAIL_" in sent, sent[:400]
    assert analyses.count(EMAIL) == 1, analyses
    assert upload(TOKEN).status_code == 400
    chat(part(TOKEN), 400)
    chat(part("Public note"), 400, TOKEN)
    chat(part(EMAIL, "x.exe"), 415)
    chat({"file_data": "!!!", "filename": "x.txt"}, 400)
    chat({"file_id": "file-unknown"}, 404)
    assert client.get("/v1/files/" + fid + "/content").content == EMAIL.encode()
    assert client.delete("/v1/files/" + fid).status_code == 200
    chat({"file_id": fid}, 404)
    print("Chat, cache, BLOCK, ownership and deletion OK", flush=True)
    for ext, attachment in fixtures(EMAIL).items():
        chat(attachment)
        sent = json.dumps(calls[-1])
        assert EMAIL not in sent and "<EMAIL_" in sent and "file_data" not in sent, ext
        before = len(analyses)
        chat(attachment)
        assert not any(EMAIL in text for text in analyses[before:]), ext
    for ext, attachment in fixtures(TOKEN).items():
        chat(attachment, 400)
    print("All seven issue formats and code, MASK, cache and BLOCK OK", flush=True)
    def responses(prompt, attachment=EMAIL):
        return client.post("/v1/responses", json={"model":"demo","input":[{"role":"user","content":[
            {"type":"input_text","text":prompt}, {"type":"input_file",**part(attachment)}]}]})
    before = len(calls)
    assert responses(TOKEN, "Public note").status_code == 400
    assert responses("Q" * 65, "X" * 64).status_code == 413
    assert len(calls) == before
    print("Mixed requests enforce BLOCK and a shared character budget OK", flush=True)
    result = responses("read")
    assert result.status_code == 200, (result.status_code, result.text[:500])
    sent = json.dumps(calls[-1])
    assert EMAIL not in sent and "<EMAIL_" in sent and "file_data" not in sent, sent[:400]
    assert "метку" in calls[-1]["instructions"]
    print("Responses OK", flush=True)
    result = responses("make-artifact")
    assert result.status_code == 200, result.text[:600]
    note = result.json()["output"][0]["content"][0]["annotations"][0]
    assert note["file_id"].startswith("file-"), note
    content = client.get("/v1/files/" + note["file_id"] + "/content")
    assert content.status_code == 200 and b"<EMAIL_" in content.content, content.text[:200]
    print("Code Interpreter download OK", flush=True)
    just_tool = client.post("/v1/responses", json={"model":"demo","input":"make-artifact " + EMAIL,
                            "tools":[{"type":"code_interpreter","container":{"type":"auto"}}]})
    assert just_tool.status_code == 200 and EMAIL not in json.dumps(calls[-1]), just_tool.text[:200]
    assert "cfile_1" not in just_tool.text
    assert client.get("/v1/containers/cntr_1/files/cfile_1/content").status_code == 400
    answer = responses("make-export")
    assert answer.status_code == 200, answer.text[:600]
    value = answer.json()["output"][0]["content"][0]["file_data"]
    assert b"<EMAIL_" in base64.b64decode(value.split(",")[-1])
    blocked = responses("make-blocked")
    assert blocked.status_code == 400, blocked.text[:300]
    print("Output attachments OK", flush=True)


def run():
    config_path = Path(sys.argv[1]).resolve()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Provider)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}"
    with tempfile.TemporaryDirectory() as work:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        config["general_settings"] = {"master_key": KEY}
        config["model_list"] = [{"model_name":"demo","litellm_params":{
            "model":"openai/demo","api_key":"sk-fake","api_base":base + "/v1"}}]
        params = config["guardrails"][0]["litellm_params"]
        params.update(presidio_analyzer_api_base=base, presidio_anonymizer_api_base=base)
        params["pii_entities_config"]["TOKEN"] = "BLOCK"
        settings = Path(work)/"config.yaml"
        settings.write_text(yaml.safe_dump(config))
        env = dict(os.environ, PYTHONPATH=str(config_path.parent), LITELLM_LOCAL_MODEL_COST_MAP="True",
                   LITELLM_MASTER_KEY=KEY, PII_NAME_REGISTRY=str(Path(work)/"names.db"),
                   PII_FILE_STORE=work + "/files", PII_FILE_PROVIDER_BASE=base+"/v1", PII_MAX_NEW_CHARS="128",
                   PII_FILE_PROVIDER_KEY="sk-fake", PYTHONUNBUFFERED="1")
        for key in ("DATABASE_URL","DIRECT_URL"):
            env.pop(key,None)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        log = Path(work)/"log"
        with log.open("w") as stream, httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=40,
                                                  headers={"Authorization":"Bearer "+KEY}) as client:
            process = subprocess.Popen(["litellm","--config",str(settings),"--port",str(port)],
                                       env=env, stdout=stream, stderr=subprocess.STDOUT)
            try:
                for _ in range(360):
                    if process.poll() is not None:
                        raise RuntimeError("proxy failed")
                    try:
                        if client.get("/health/liveliness").is_success:
                            break
                    except httpx.ConnectError:
                        pass
                    time.sleep(.25)
                else:
                    raise RuntimeError("proxy timeout")
                check(client)
            except Exception:
                print(log.read_text()[-2400:])
                raise
            finally:
                process.terminate()
                process.wait(timeout=20)
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    run()
