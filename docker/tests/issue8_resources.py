"""Run #8's real HTTP acceptance profile on isolated, disposable Linux containers."""
import argparse
import concurrent.futures
import json
import subprocess
import threading
import time
import urllib.request
from pathlib import Path


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def request(url, payload=None):
    body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as response:
        return json.load(response)


def sample(size, index):
    sentence = "Заседание завершилось согласно утвержденному порядку. "
    chars = list((sentence * (size // len(sentence) + 1))[:size])
    positions = sorted({1, size // 2, size - 40, *range(5000, size - 40, 10000)})
    expected = set()
    for pos in positions:
        email = f"doc{index}x{pos}@example.org"
        chars[pos:pos + len(email) + 2] = " " + email + " "
        expected.add((pos + 1, pos + 1 + len(email)))
    return "".join(chars), expected


def profile(image, size, clients, limit, gateway_image=None):
    inputs = [sample(size, n) for n in range(clients)]
    cid = docker("run", "-d", "--memory", limit, "--memory-swap", limit,
                 "-e", "HF_HUB_OFFLINE=1", "-p", "127.0.0.1::5001", image)
    try:
        port = docker("port", cid, "5001/tcp").rsplit(":", 1)[1]
        url = f"http://127.0.0.1:{port}"
        for _ in range(120):
            try:
                if request(url + "/health")["detector_ready"]:
                    break
            except (OSError, ValueError):
                time.sleep(1)
        else:
            raise RuntimeError("PII service did not become ready")
        warm = {"text": "Звонил Петров Иван Сергеевич"}
        def check_health():
            assert any(r["entity_type"] == "NAME" for r in request(url + "/analyze", warm))
        check_health()
        barrier = threading.Barrier(clients)

        def analyze(entry):
            text, expected = entry
            barrier.wait(timeout=10)
            findings = request(url + "/analyze", {"text": text})
            actual = {(r["start"], r["end"]) for r in findings if r["entity_type"] == "EMAIL"}
            assert actual == expected, (len(expected), len(actual), list(expected - actual)[:3])
        start = time.monotonic()
        with concurrent.futures.ThreadPoolExecutor(max_workers=clients) as pool:
            list(pool.map(analyze, inputs))
        duration = time.monotonic() - start
        check_health()
        peak = int(docker("exec", cid, "cat", "/sys/fs/cgroup/memory.peak"))
        maximum = int(docker("exec", cid, "cat", "/sys/fs/cgroup/memory.max"))
        events = dict(line.split() for line in docker("exec", cid, "cat", "/sys/fs/cgroup/memory.events").splitlines())
        restarts = int(docker("inspect", "-f", "{{.RestartCount}}", cid))
        row = dict(chars=size, clients=clients, peak_MiB=round(peak / 2**20, 2),
                   seconds=round(duration, 2), oom=int(events["oom"]), kills=int(events["oom_kill"]),
                   restarts=restarts, verified_emails_per_doc=len(inputs[0][1]))
        print(json.dumps(row), flush=True)
        assert peak < maximum and not any((row["oom"], row["kills"], restarts))
        if gateway_image:
            config_dir = Path(__file__).resolve().parents[1]
            print(docker("run", "--rm", "--network", "container:" + cid,
                         "-v", f"{config_dir}:/contracts:ro", "-e", "PYTHONPATH=/contracts",
                         "--entrypoint", "python", gateway_image, "/contracts/tests/dialog_labels.py",
                         "--live", "http://127.0.0.1:5001/"), flush=True)
            for script in ("dialog_cache_gateway.py", "files_gateway.py"):
                print(docker("run", "--rm", "--network", "container:" + cid,
                             "-v", f"{config_dir}:/contracts:ro", "-e", "PYTHONPATH=/contracts",
                             "-e", "PII_ACCEPTANCE_ONLY=1", "-e", "PII_LIVE_ANALYZER=http://127.0.0.1:5001",
                             "--entrypoint", "python", gateway_image, f"/contracts/tests/{script}",
                             "/contracts/litellm_config.yaml"), flush=True)
        return peak
    except Exception:
        print(docker("inspect", "-f", "{{.State.Status}} oom={{.State.OOMKilled}}", cid), flush=True)
        raise
    finally:
        docker("rm", "-f", cid)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument("--single", type=int, help="run a single 2 GiB baseline point")
    parser.add_argument("--gateway-image", help="also check the configured LiteLLM hooks against the service")
    args = parser.parse_args()
    if args.single:
        profile(args.image, args.single, 1, "2g", args.gateway_image)
    else:
        peaks = [profile(args.image, size, 1, "2g") for size in (50000, 200000, 500000, 1000000)]
        profile(args.image, 1000000, 2, "6g", args.gateway_image)
        assert peaks[-1] - peaks[0] <= 128 * 2**20, "NLP memory growth exceeded 128 MiB"
