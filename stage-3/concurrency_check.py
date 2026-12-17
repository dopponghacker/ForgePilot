import concurrent.futures
import json
import os
import time
import urllib.error
import urllib.request

BASE = os.environ.get("STAGE3_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
COUNT = int(os.environ.get("STAGE3_CONCURRENCY_COUNT", "50"))
TIMEOUT = float(os.environ.get("STAGE3_REQUEST_TIMEOUT", "1.0"))


def request(path, payload=None, headers=None, timeout=TIMEOUT):
    data = None if payload is None else json.dumps(payload).encode()
    req = urllib.request.Request(BASE + path, data=data, headers=headers or {}, method="POST" if data is not None else "GET")
    start = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            response.read()
            return response.status, time.perf_counter() - start
    except Exception as exc:
        return type(exc).__name__, time.perf_counter() - start


reset_payload = {"teams": [], "deployments": [], "feed_token": "f", "scanner_token": "s", "ops_token": "ops"}
reset_headers = {"Content-Type": "application/json"}
for _ in range(30):
    status, elapsed = request("/_test/reset", reset_payload, reset_headers, 5)
    if status == 204:
        break
    time.sleep(0.1)
if status != 204:
    raise SystemExit("reset failed: %r in %.3fs" % (status, elapsed))
barrier = __import__("threading").Barrier(COUNT)


def summary(_):
    barrier.wait()
    return request("/summary", headers={"Authorization": "Bearer ops"})


start = time.perf_counter()
with concurrent.futures.ThreadPoolExecutor(max_workers=COUNT) as pool:
    results = list(pool.map(summary, range(COUNT)))
elapsed = time.perf_counter() - start
ok = sum(status == 200 for status, _ in results)
latencies = [duration for status, duration in results if status == 200]
print(json.dumps({"requests": COUNT, "ok": ok, "failed": COUNT - ok,
                  "max_success_seconds": max(latencies, default=None), "wall_seconds": elapsed,
                  "failures": [status for status, _ in results if status != 200]}))
if ok != COUNT or any(duration > TIMEOUT for status, duration in results if status == 200):
    raise SystemExit(1)
