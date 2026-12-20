"""HTTP contracts for bounded PII processing. The probe stands in for expensive NLP."""
import asyncio
import json
import socket
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from presidio_analyzer import RecognizerResult

import pii_detector
from docker.pii_service.main import app


class Probe:
    def __init__(self):
        self.windows = []
        self.entered = threading.Event()
        self.resume = threading.Event()
        self.resume.set()

    def analyze_window(self, text, language):
        self.windows.append(text)
        self.entered.set()
        if len(self.windows) == 1 and not self.resume.wait(10):
            raise TimeoutError("test worker did not resume")
        word = "a@example.org"
        start = text.find(word)
        if start < 0:
            return []
        return [RecognizerResult("EMAIL", start, start + len(word), 1.0)]


@pytest.fixture
def service(monkeypatch, request):
    probe = Probe()
    monkeypatch.setattr(pii_detector, "HybridPIIDetector", lambda **kw: probe)
    settings = {
        "PII_WINDOW_CHARS": 48, "PII_OVERLAP_CHARS": 16,
        "PII_MAX_BODY_BYTES": 1024, "PII_MAX_ACTIVE": 1,
        "PII_MAX_QUEUED": 1, "PII_MAX_INFLIGHT_BYTES": 1536,
        "PII_QUEUE_TIMEOUT_SECONDS": 0.3,
    }
    settings.update(getattr(request, "param", {}))
    for name, value in settings.items():
        monkeypatch.setenv(name, str(value))
    with TestClient(app) as client:
        yield client, probe


@pytest.mark.parametrize("shift", range(17))
def test_bounded_windows_global_unicode_offsets(service, shift):
    client, probe = service
    prefix = "🙂 е\u0308\r\n" + "аб " * 9 + " " * shift
    text = prefix + "a@example.org), " + "далее " * 14
    response = client.post("/analyze", json={"text": text})
    assert response.status_code == 200
    assert response.json() == [dict(entity_type="EMAIL", start=len(prefix),
                                    end=len(prefix) + 13, score=1.0)]
    assert max(map(len, probe.windows)) <= 80


def test_full_name_found_by_second_window_replaces_partial_first_finding(service, monkeypatch):
    client, probe = service
    full = "Анна Соколова"
    text = "да " * 14 + full + " приехала вчера. Проверено."

    def recognize(window, language):
        # A contextual recognizer can classify the same mention differently
        # when only one of its windows contains the trailing cue.
        surface = full if "Проверено" in window else "Анна"
        pos = window.find(surface)
        return [] if pos < 0 else [RecognizerResult("NAME", pos, pos + len(surface), 0.9)]

    monkeypatch.setattr(probe, "analyze_window", recognize)
    response = client.post("/analyze", json={"text": text})
    assert response.status_code == 200
    assert [(r["start"], r["end"]) for r in response.json()] == [(42, 55)]


def test_first_and_last_character_of_document(service):
    client, probe = service
    for size in (0, 1, 47, 48, 49, 97):
        for at_end in (False, True):
            address = "a@example.org" if size >= 13 else ""
            padding = " " * (size - len(address))
            text = padding + address if at_end else address + padding
            probe.windows.clear()
            response = client.post("/analyze", json={"text": text})
            assert response.status_code == 200
            spans = [(r["start"], r["end"]) for r in response.json()]
            offset = len(padding) if at_end else 0
            assert spans == ([(offset, offset + 13)] if address else [])
            assert all(0 < len(window) <= 80 for window in probe.windows)


def test_single_active_request_finishes_its_document_before_next_analysis(service, monkeypatch):
    from contextlib import asynccontextmanager
    client, probe = service
    limits = app.state.processing
    original = limits.slot
    queued = threading.Event()
    @asynccontextmanager
    async def observed(request):
        if request.headers.get("x-test") == "short":
            queued.set()
        async with original(request):
            yield
    monkeypatch.setattr(limits, "slot", observed)
    probe.resume.clear()
    with ThreadPoolExecutor(max_workers=2) as pool:
        long = pool.submit(client.post, "/analyze", json={"text": "ab " * 90})
        try:
            assert probe.entered.wait(3)
            short = pool.submit(client.post, "/analyze", json={"text": "short"}, headers={"x-test": "short"})
            assert queued.wait(3)
        finally:
            probe.resume.set()
        assert short.result().status_code == long.result().status_code == 200
    assert len(probe.windows) > 2
    assert probe.windows[-1] == "short"


def test_overlapping_views_mask_the_whole_address_but_keep_neighbors(service, monkeypatch):
    from presidio_anonymizer import AnonymizerEngine
    client, probe = service
    limits = app.state.processing
    limits.window, limits.overlap = 16, 8
    text = "one two three four five six seven eight"
    def recognize(chunk, language):
        segments = [(8, 18)] if chunk.startswith("one") else [(14, 23), (24, 27)]
        return [RecognizerResult("ADDRESS", chunk.index(text[a:b]), chunk.index(text[a:b]) + b-a, .8)
                for a, b in segments if text[a:b] in chunk]
    monkeypatch.setattr(probe, "analyze_window", recognize)
    monkeypatch.setattr(probe, "_anonymizer", AnonymizerEngine(), raising=False)
    hits = client.post("/analyze", json={"text": text}).json()
    assert [(h["start"], h["end"]) for h in hits] == [(8, 23), (24, 27)]
    masked = client.post("/anonymize", json={"text": text, "analyzer_results": hits}).json()["text"]
    assert text[8:18] not in masked and masked.endswith(" seven eight")


def test_explicit_empty_analysis_is_final(service):
    client, probe = service
    response = client.post("/anonymize", json={"text": "уже проверено", "analyzer_results": []})
    assert response.json() == {"text": "уже проверено", "items": []}
    assert not probe.windows


@pytest.mark.parametrize("endpoint", ["/analyze", "/anonymize"])
def test_body_limit_before_recognition(service, endpoint):
    client, probe = service
    body = b'{"text":"ok"}'
    body += b" " * (1024 - len(body))
    assert client.post(endpoint, content=body, headers={"content-type":"application/json"}).status_code == 200
    probe.windows.clear()
    response = client.post(endpoint, content=body + b" ", headers={"content-type":"application/json"})
    assert response.status_code == 413
    assert not probe.windows


def test_chunked_upload_size_limit(service):
    client, probe = service
    response = client.post("/analyze", content=iter([b'{"text":"', b'a' * 1024, b'"}']),
                           headers={"content-type":"application/json"})
    assert response.status_code == 413
    assert not probe.windows


@pytest.mark.parametrize("cut", [1, 6, 12])
def test_unbroken_text_preserves_email_across_hard_cut(service, cut):
    client, probe = service
    email = "a@example.org"
    prefix = "·" * (96 - cut)
    text = prefix + email + "·" * 100
    response = client.post("/analyze", json={"text": text})
    assert response.status_code == 200
    assert response.json() == [dict(entity_type="EMAIL", start=len(prefix),
                                    end=len(prefix) + len(email), score=1.0)]
    assert max(map(len, probe.windows)) <= 48 + 2 * 16


@pytest.mark.parametrize("endpoint", ["/health", "/analyze", "/anonymize"])
def test_not_ready_has_a_machine_readable_reason(service, monkeypatch, endpoint):
    monkeypatch.setattr("docker.pii_service.main._detector", None)
    client, _ = service
    response = client.get(endpoint) if endpoint == "/health" else client.post(endpoint, json={"text": "test"})
    assert response.status_code == 503
    assert response.headers["X-PII-Error"] == "not_ready"


def test_queue_times_out_and_recovers(service):
    client, probe = service
    probe.resume.clear()
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.post, "/analyze", json={"text": "первый"})
        try:
            assert probe.entered.wait(3)
            response = client.post("/analyze", json={"text": "второй"})
        finally:
            probe.resume.set()
        assert first.result().status_code == 200
    assert response.status_code == 503
    assert response.headers["X-PII-Error"] == "queue_timeout"
    assert probe.windows == ["первый"]
    assert client.post("/analyze", json={"text": "дальше"}).status_code == 200


@pytest.mark.parametrize("service", [{"PII_MAX_ACTIVE": 2}], indirect=True)
def test_byte_budget_blocks_large_peer_but_allows_small_peer(service):
    client, probe = service
    probe.resume.clear()
    headers = {"content-type": "application/json"}
    body = b'{"text":"ok"}'.ljust(900)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(client.post, "/analyze", content=body, headers=headers)
        try:
            assert probe.entered.wait(3)
            response = client.post("/analyze", content=body, headers=headers)
            assert response.status_code == 503
            assert response.headers["X-PII-Error"] == "busy"
            assert client.post("/analyze", json={"text": "small"}).status_code == 200
        finally:
            probe.resume.set()
        assert first.result().status_code == 200
    assert client.post("/analyze", content=body, headers=headers).status_code == 200


def test_disconnect_stops_after_current_window(service):
    client, probe = service
    probe.resume.clear()

    async def exchange():
        events = asyncio.Queue()
        body = json.dumps({"text": "слово " * 40}, ensure_ascii=False).encode()
        await events.put({"type": "http.request", "body": body})
        scope = {"type": "http", "method": "POST", "scheme": "http", "path": "/analyze",
                 "root_path": "", "query_string": b"", "http_version": "1.1",
                 "headers": [(b"content-type", b"application/json")]}
        sent = []

        async def send(message):
            sent.append(message)

        task = asyncio.create_task(app(scope, events.get, send))
        try:
            assert await asyncio.to_thread(probe.entered.wait, 3)
            await events.put({"type": "http.disconnect"})
        finally:
            probe.resume.set()
        await task
        assert not any(m.get("status") == 200 for m in sent)

    client.portal.call(exchange)
    assert len(probe.windows) == 1


@pytest.mark.parametrize("endpoint", ["/analyze", "/anonymize"])
def test_real_socket_disconnect_cancels_active_and_waiting_requests(service, endpoint):
    import uvicorn
    from uvicorn.protocols.http.h11_impl import H11Protocol

    client, probe = service
    gone = threading.Event()
    waiting_parsed = threading.Event()

    class ObservedHTTP(H11Protocol):
        def connection_lost(self, exc):
            super().connection_lost(exc)
            gone.set()

    async def observe(scope, receive, send):
        async def watch_receive():
            event = await receive()
            if event.get("body") == b'{"text":"waiting"}':
                waiting_parsed.set()
            return event
        await app(scope, watch_receive, send)

    server = uvicorn.Server(uvicorn.Config(observe, http=ObservedHTTP, lifespan="off",
                                           access_log=False, log_config=None))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        address = listener.getsockname()
        running = client.portal.start_task_soon(server.serve, [listener])
        probe.resume.clear()
        try:
            with socket.create_connection(address, timeout=3) as active:
                def post(stream, body):
                    headers = (f"POST {endpoint} HTTP/1.1\r\nHost: localhost\r\n"
                               f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n")
                    stream.sendall(headers.encode() + body)
                post(active, json.dumps({"text": "ab " * 90}).encode())
                assert probe.entered.wait(3)
                with socket.create_connection(address, timeout=3) as waiting:
                    post(waiting, b'{"text":"waiting"}')
                    assert waiting_parsed.wait(3)
                assert gone.wait(3)
                gone.clear()
            assert gone.wait(3)
        finally:
            probe.resume.set()
            server.should_exit = True
            running.result(timeout=5)
    assert len(probe.windows) == 1
    assert client.post("/analyze", json={"text": "recovered"}).status_code == 200
