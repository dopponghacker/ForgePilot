import copy
import json
import hashlib
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from urllib.request import Request, urlopen

TMP = tempfile.TemporaryDirectory()
os.environ["EXPOSURE_DB"] = os.path.join(TMP.name, "state.sqlite3")
import app


class ServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        app.STORE = app.Store()
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        TMP.cleanup()

    def call(self, method, path, body=None, token=None, key=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {}
        if body is not None: headers["Content-Type"] = "application/json"
        if token: headers["Authorization"] = "Bearer " + token
        if key: headers["Idempotency-Key"] = key
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=2) as resp:
                return resp.status, json.loads(resp.read()) if resp.headers.get("Content-Length") != "0" else None
        except Exception as e:
            if hasattr(e, "code"):
                payload = e.read()
                e.close()
                return e.code, json.loads(payload) if payload else None
            raise

    def reset(self):
        status, _ = self.call("POST", "/_test/reset", {
            "teams": [{"team_id": "t1", "token": "team-token"}],
            "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 3]}],
            "feed_token": "feed-token", "scanner_token": "scanner-token", "ops_token": "ops-token"})
        self.assertEqual(status, 204)

    def test_exposure_plan_and_summary(self):
        self.reset()
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "feed-token", "r1")[0], 201)
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "1.2.0", "day": 0}, "feed-token", "r2")[0], 201)
        a = {"advisory_id": "A1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "1.2.0"}], "severity": 75, "likelihood": 120, "day": 1}
        self.assertEqual(self.call("POST", "/advisories", a, "feed-token", "a1")[0], 201)
        scan = {"day": 2, "packages": [{"package": "libz", "version": "1.0.0"}]}
        self.assertEqual(self.call("POST", "/deployments/d1/scans", scan, "scanner-token", "s1")[0], 200)
        _, exposures = self.call("GET", "/exposures", token="team-token")
        self.assertEqual(exposures["exposures"][0]["fix_by"], 32)
        status, plan = self.call("POST", "/plans", {"day": 3, "slots": 1}, "ops-token", "p1")
        self.assertEqual(status, 201)
        self.assertEqual(plan["plan"]["upgrades"], [{"deployment_id": "d1", "package": "libz", "version": "1.2.0"}])
        _, summary = self.call("GET", "/summary", token="ops-token")
        self.assertEqual(summary["open_exposures"], 1)
        self.assertEqual(summary["risk"], 225)

    def test_idempotency_survives_store_restart_and_stale_retry(self):
        self.reset()
        body = {"package": "libz", "version": "1.0.0", "day": 5}
        first = self.call("POST", "/releases", body, "feed-token", "persist-key")
        app.STORE = app.Store()
        replay = self.call("POST", "/releases", body, "feed-token", "persist-key")
        self.assertEqual(first, replay)
        self.assertEqual(self.call("POST", "/releases", {}, "feed-token", "persist-key")[0], 422)
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "2.0.0", "day": 5}, "feed-token", "persist-key")[0], 409)
        stale = self.call("POST", "/releases", {"package": "libz", "version": "2.0.0", "day": 4}, "feed-token", "stale-key")
        self.assertEqual(stale[0], 409)
        self.assertEqual(self.call("POST", "/releases", body, "feed-token", "persist-key"), first)

    def test_error_order_role_body_and_id(self):
        self.reset()
        self.assertEqual(self.call("POST", "/deployments/missing/scans", {}, "team-token", "k")[0], 403)
        self.assertEqual(self.call("POST", "/deployments/missing/scans", {}, "scanner-token", "k")[0], 404)
        self.assertEqual(self.call("POST", "/releases", {}, "feed-token", "k")[0], 422)

    def test_export_import_round_trip(self):
        self.reset()
        status, exported = self.call("GET", "/_test/export")
        self.assertEqual(status, 200)
        self.assertEqual(self.call("POST", "/_test/reset", {"teams": [], "deployments": [], "feed_token": "f", "scanner_token": "s", "ops_token": "o"})[0], 204)
        self.assertEqual(self.call("POST", "/_test/import", exported)[0], 204)
        self.assertEqual(self.call("GET", "/health")[0], 200)

    def test_malformed_import_is_rejected_without_replacing_state(self):
        self.reset()
        _, exported = self.call("GET", "/_test/export")
        exported["state"]["deployments"] = []
        exported["sha256"] = hashlib.sha256(app.json_bytes(exported["state"])).hexdigest()
        self.assertEqual(self.call("POST", "/_test/import", exported)[0], 422)
        self.assertEqual(self.call("GET", "/deployments/d1", token="team-token")[0], 200)

    def test_import_rejects_inconsistent_exposures_atomically(self):
        self.reset()
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 6}, "feed-token", "ir1")[0], 201)
        advisory = {"advisory_id": "A1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 75, "likelihood": 120, "day": 6}
        self.assertEqual(self.call("POST", "/advisories", advisory, "feed-token", "ia1")[0], 201)
        scan = {"day": 6, "packages": [{"package": "libz", "version": "1.0.0"}]}
        self.assertEqual(self.call("POST", "/deployments/d1/scans", scan, "scanner-token", "is1")[0], 200)

        def tampered_export(field, value):
            _, exported_state = self.call("GET", "/_test/export")
            exported_state["state"]["exposures"][0][field] = value
            exported_state["sha256"] = hashlib.sha256(app.json_bytes(exported_state["state"])).hexdigest()
            return exported_state

        for field, value in (("package", "ghost"), ("version", "2.0.0"), ("fix_by", 37), ("opened_day", 5)):
            with self.subTest(field=field):
                payload = tampered_export(field, value)
                self.assertEqual(self.call("POST", "/_test/import", payload)[0], 422)
                _, actual = self.call("GET", "/exposures", token="team-token")
                exposure = actual["exposures"][0]
                self.assertEqual(exposure["package"], "libz")
                self.assertEqual(exposure["version"], "1.0.0")
                self.assertEqual(exposure["fix_by"], 36)
                self.assertEqual(exposure["opened_day"], 6)

    def test_import_rejects_future_or_inconsistent_deployment_history_atomically(self):
        self.reset()
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 6}, "feed-token", "hr1")[0], 201)
        advisory = {"advisory_id": "A1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 75, "likelihood": 120, "day": 6}
        self.assertEqual(self.call("POST", "/advisories", advisory, "feed-token", "ha1")[0], 201)
        scan = {"day": 6, "packages": [{"package": "libz", "version": "1.0.0"}]}
        self.assertEqual(self.call("POST", "/deployments/d1/scans", scan, "scanner-token", "hs1")[0], 200)
        _, before = self.call("GET", "/summary", token="ops-token")
        self.assertEqual(before["risk"], 225)

        _, exported = self.call("GET", "/_test/export")
        deployment = exported["state"]["deployments"]["d1"]
        deployment["history"][0]["day"] = 99
        deployment["history"][0]["criticality"] = 5
        deployment["criticality"] = 5
        exported["sha256"] = hashlib.sha256(app.json_bytes(exported["state"])).hexdigest()

        self.assertEqual(self.call("POST", "/_test/import", exported)[0], 422)
        _, current = self.call("GET", "/deployments/d1", token="team-token")
        self.assertEqual(current["deployment"]["criticality"], 3)
        _, after = self.call("GET", "/summary", token="ops-token")
        self.assertEqual(after["risk"], 225)

    def test_import_rejects_future_dated_state_records_atomically(self):
        self.reset()
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "feed-token", "fd1")[0], 201)
        advisory = {"advisory_id": "A1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 75, "likelihood": 120, "day": 0}
        self.assertEqual(self.call("POST", "/advisories", advisory, "feed-token", "fa1")[0], 201)
        self.assertEqual(self.call("POST", "/advisories/A1/exploited", {"day": 0}, "feed-token", "fx1")[0], 200)
        scan = {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}
        self.assertEqual(self.call("POST", "/deployments/d1/scans", scan, "scanner-token", "fs1")[0], 200)
        self.assertEqual(self.call("POST", "/deployments/d1/changes", {"day": 0, "criticality": 3}, "ops-token", "fc1")[0], 200)
        self.assertEqual(self.call("POST", "/plans", {"day": 0, "slots": 0}, "ops-token", "fp1")[0], 201)
        _, baseline = self.call("GET", "/_test/export")

        def future_release(state):
            state["releases"][0]["day"] = 99

        def future_published_advisory(state):
            state["advisories"]["A1"]["published_day"] = 99

        def future_exploit(state):
            state["advisories"]["A1"]["exploited_day"] = 99

        def future_scan(state):
            state["deployments"]["d1"]["last_scan_day"] = 99

        def future_history(state):
            state["deployments"]["d1"]["history"][-1]["day"] = 99

        def future_plan(state):
            plan = state["plans"].pop("0")
            plan["day"] = 99
            state["plans"]["99"] = plan

        mutations = (
            ("release day", future_release),
            ("advisory publication day", future_published_advisory),
            ("exploited day", future_exploit),
            ("last scan day", future_scan),
            ("deployment history day", future_history),
            ("plan day", future_plan),
        )
        for label, mutate in mutations:
            with self.subTest(label=label):
                payload = {"state": copy.deepcopy(baseline["state"])}
                mutate(payload["state"])
                payload["sha256"] = hashlib.sha256(app.json_bytes(payload["state"])).hexdigest()
                self.assertEqual(self.call("POST", "/_test/import", payload)[0], 422)
                _, current = self.call("GET", "/_test/export")
                self.assertEqual(current["state"], baseline["state"])

    def test_import_rejects_idempotency_success_missing_from_state_atomically(self):
        self.reset()
        _, baseline = self.call("GET", "/_test/export")
        state = copy.deepcopy(baseline["state"])
        release = {"package": "libz", "version": "1.0.0", "day": 99}
        request_hash = hashlib.sha256(b"POST\0/releases\0" + app.json_bytes(release)).hexdigest()
        state["idempotency"]["feed\0k"] = {
            "hash": request_hash,
            "status": 201,
            "body": {"release": release},
        }
        forged = {"state": state, "sha256": hashlib.sha256(app.json_bytes(state)).hexdigest()}

        self.assertEqual(self.call("POST", "/_test/import", forged)[0], 422)
        _, current = self.call("GET", "/_test/export")
        self.assertEqual(current["state"], baseline["state"])

    def test_import_rejects_forged_idempotency_refusal_atomically(self):
        self.reset()
        _, baseline = self.call("GET", "/_test/export")
        state = copy.deepcopy(baseline["state"])
        release = {"package": "libz", "version": "1.0.0", "day": 0}
        state["sequence"] = 1
        state["idempotency"]["feed\0k"] = {
            "hash": hashlib.sha256(b"POST\0/releases\0" + app.json_bytes(release)).hexdigest(),
            "status": 409,
            "body": {"error": {"code": "stale_time", "message": "The request day is earlier than the highest accepted day."}},
            "request": {"method": "POST", "path": "/releases", "body": release},
            "sequence": 1,
        }
        forged = {"state": state, "sha256": hashlib.sha256(app.json_bytes(state)).hexdigest()}

        self.assertEqual(self.call("POST", "/_test/import", forged)[0], 422)
        _, current = self.call("GET", "/_test/export")
        self.assertEqual(current["state"], baseline["state"])

    def test_import_accepts_service_idempotency_records(self):
        self.reset()
        missing_scan = {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}
        self.assertEqual(self.call("POST", "/deployments/d1/scans", missing_scan, "scanner-token", "valid-missing-release")[0], 409)
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "feed-token", "valid-r1")[0], 201)
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "1.2.0", "day": 0}, "feed-token", "valid-r2")[0], 201)
        advisory = {"advisory_id": "A1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "1.2.0"}], "severity": 75, "likelihood": 120, "day": 0}
        self.assertEqual(self.call("POST", "/advisories", advisory, "feed-token", "valid-a1")[0], 201)
        self.assertEqual(self.call("POST", "/advisories/A1/exploited", {"day": 0}, "feed-token", "valid-x1")[0], 200)
        scan = {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}
        self.assertEqual(self.call("POST", "/deployments/d1/scans", scan, "scanner-token", "valid-s1")[0], 200)
        change = {"day": 0, "criticality": 4, "windows": [1, 4]}
        self.assertEqual(self.call("POST", "/deployments/d1/changes", change, "ops-token", "valid-c1")[0], 200)
        self.assertEqual(self.call("POST", "/tokens", {"feed": True, "token": "feed-new", "day": 0}, "ops-token", "valid-t1")[0], 200)
        self.assertEqual(self.call("POST", "/plans", {"day": 0, "slots": 1}, "ops-token", "valid-p1")[0], 201)
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "feed-new", "valid-duplicate")[0], 409)
        _, exported = self.call("GET", "/_test/export")
        self.assertEqual(self.call("POST", "/_test/reset", {"teams": [], "deployments": [], "feed_token": "f", "scanner_token": "s", "ops_token": "o"})[0], 204)
        self.assertEqual(self.call("POST", "/_test/import", exported)[0], 204)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", missing_scan, "scanner-token", "valid-missing-release")[0], 409)


if __name__ == "__main__":
    unittest.main()
