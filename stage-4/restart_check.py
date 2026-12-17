"""Seed or replay a release to check durable idempotency across container restart."""

import json
import os
import sys
import urllib.error
import urllib.request


BASE_URL = os.environ.get("STAGE4_BASE_URL", "http://127.0.0.1:8080").rstrip("/")
TOKEN = "restart-check-feed"
KEY = "restart-check-release"
BODY = {"package": "restart-check", "version": "1.0.0", "day": 0}
EXPECTED = {
    "release": {
        "ecosystem": "plain",
        "package": "restart-check",
        "version": "1.0.0",
        "day": 0,
        "requires": [],
    }
}
RESET = {
    "teams": [],
    "deployments": [],
    "feed_token": TOKEN,
    "scanner_token": "restart-check-scanner",
    "ops_token": "restart-check-ops",
}


def request(path, method="GET", payload=None, headers=None):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(BASE_URL + path, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for key, value in (headers or {}).items():
        req.add_header(key, value)
    try:
        response = urllib.request.urlopen(req, timeout=3)
    except urllib.error.HTTPError as error:
        response = error
    with response:
        raw = response.read()
        return response.status, json.loads(raw) if raw else None


def main():
    if len(sys.argv) != 2 or sys.argv[1] not in {"seed", "replay"}:
        raise SystemExit("usage: python restart_check.py seed|replay")

    if sys.argv[1] == "seed":
        status, body = request("/_test/reset", "POST", RESET)
        assert status == 204 and body is None, (status, body)

    status, body = request(
        "/releases",
        "POST",
        BODY,
        {
            "Authorization": "Bearer " + TOKEN,
            "Idempotency-Key": KEY,
        },
    )
    assert status == 201, (status, body)
    assert body == EXPECTED, body
    print(json.dumps({"phase": sys.argv[1], "status": status, "body": body}, sort_keys=True))


if __name__ == "__main__":
    main()
