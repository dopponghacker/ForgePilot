import hashlib
import json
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
        cls.server.shutdown(); cls.server.server_close(); TMP.cleanup()

    def call(self, method, path, body=None, token=None, key=None):
        data = None if body is None else json.dumps(body).encode()
        headers = {}
        if body is not None: headers["Content-Type"] = "application/json"
        if token: headers["Authorization"] = "Bearer " + token
        if key: headers["Idempotency-Key"] = key
        req = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(req, timeout=2) as resp:
                raw = resp.read()
                return resp.status, (json.loads(raw) if "application/json" in resp.headers.get("Content-Type", "") else raw.decode("utf-8")) if raw else None
        except Exception as exc:
            if hasattr(exc, "code"):
                raw = exc.read(); exc.close()
                return exc.code, json.loads(raw) if raw else None
            raise

    def reset(self, two=False):
        deps = [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 3]}]
        if two: deps.append({"deployment_id": "d2", "team_id": "t1", "criticality": 3, "windows": [0, 3]})
        status, _ = self.call("POST", "/_test/reset", {
            "teams": [{"team_id": "t1", "token": "team-token"}], "deployments": deps,
            "feed_token": "feed-token", "scanner_token": "scanner-token", "ops_token": "ops-token"})
        self.assertEqual(status, 204)

    def release(self, eco, pkg, v, key):
        return self.call("POST", "/releases", {"ecosystem": eco, "package": pkg, "version": v, "day": 0}, "feed-token", key)

    def test_ecosystem_versions_and_equivalence(self):
        self.assertLess(app.version("1.4.0-rc.2", "wren"), app.version("1.4.0-rc.10", "wren"))
        self.assertLess(app.version("1.4.0-rc.10+build.7", "wren"), app.version("1.4.0", "wren"))
        self.assertEqual(app.version("1.4.0+one", "wren"), app.version("1.4.0+two", "wren"))
        self.assertEqual(app.version("1.4", "heron"), app.version("1.4.0", "heron"))
        self.assertLess(app.version("2!0.9.dev2", "heron"), app.version("2!0.9rc1", "heron"))
        self.assertLess(app.version("2:0.9~rc1-1", "crane"), app.version("2:0.9-1", "crane"))
        self.assertLess(app.version("1.9.0"), app.version("1.10.0"))
        for eco, invalid in (("plain", "1.2"), ("wren", "1.0.0-rc.01"), ("heron", "1.0.0-rc"), ("crane", "v1.2")):
            with self.subTest(eco=eco, invalid=invalid), self.assertRaises(app.ApiError): app.version(invalid, eco)

    def test_ecosystem_identity_order_and_exposure_filter(self):
        self.reset()
        self.assertEqual(self.release("wren", "libz", "1.0.0", "r1")[0], 201)
        self.assertEqual(self.release("crane", "libz", "1.2-1", "r2")[0], 201)
        self.assertEqual(self.release("plain", "alpha", "1.0.0", "r3")[0], 201)
        # A wren metadata-only spelling is the same released version.
        self.assertEqual(self.release("wren", "libz", "1.0.0+build.4", "r4")[0], 409)
        scan = {"day": 0, "packages": [
            {"ecosystem": "wren", "package": "libz", "version": "1.0.0"},
            {"ecosystem": "crane", "package": "libz", "version": "1.2-1"},
            {"package": "alpha", "version": "1.0.0"}]}
        self.assertEqual(self.call("POST", "/deployments/d1/scans", scan, "scanner-token", "s1")[0], 200)
        _, dep = self.call("GET", "/deployments/d1", token="team-token")
        self.assertEqual([(x["ecosystem"], x["package"]) for x in dep["deployment"]["packages"]], [("crane", "libz"), ("plain", "alpha"), ("wren", "libz")])

        adv = {"advisory_id": "W1", "ecosystem": "wren", "package": "libz", "ranges": [{"introduced": "1.0.0-rc.1", "fixed": "1.0.0"}], "severity": 75, "likelihood": 20, "day": 0}
        self.assertEqual(self.call("POST", "/advisories", adv, "feed-token", "a1")[0], 201)
        # Releasing and scanning an affected pre-release opens an ecosystem-qualified exposure.
        self.assertEqual(self.release("wren", "libz", "1.0.0-rc.1", "r5")[0], 201)
        scan["packages"][0]["version"] = "1.0.0-rc.1"
        self.assertEqual(self.call("POST", "/deployments/d1/scans", scan, "scanner-token", "s2")[0], 200)
        _, all_rows = self.call("GET", "/exposures", token="team-token")
        _, filtered = self.call("GET", "/exposures?ecosystem=wren", token="team-token")
        self.assertEqual(len(all_rows["exposures"]), 1)
        self.assertEqual(filtered["exposures"][0]["ecosystem"], "wren")
        self.assertEqual(self.call("GET", "/exposures?ecosystem=bogus", token="ops-token")[0], 422)

    def test_shared_plan_slots_yanks_and_freezes(self):
        self.reset(two=True)
        self.assertEqual(self.release("heron", "libz", "1.0", "r1")[0], 201)
        self.assertEqual(self.release("heron", "libz", "2.0", "r2")[0], 201)
        adv = {"advisory_id": "A1", "ecosystem": "heron", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 80, "likelihood": 10, "day": 0}
        self.assertEqual(self.call("POST", "/advisories", adv, "feed-token", "a1")[0], 201)
        for did, key in (("d1", "s1"), ("d2", "s2")):
            self.assertEqual(self.call("POST", f"/deployments/{did}/scans", {"day": 0, "packages": [{"ecosystem": "heron", "package": "libz", "version": "1.0"}]}, "scanner-token", key)[0], 200)
        status, plan = self.call("POST", "/plans", {"day": 0, "slots": 1}, "ops-token", "p1")
        self.assertEqual(status, 201)
        self.assertEqual(len(plan["plan"]["upgrades"]), 2)
        self.assertTrue(all(u["version"] == "2.0" and u["ecosystem"] == "heron" for u in plan["plan"]["upgrades"]))

        self.reset(two=True)
        self.release("heron", "libz", "1.0", "fr1"); self.release("heron", "libz", "2.0", "fr2")
        self.call("POST", "/advisories", adv, "feed-token", "fa1")
        for did, key in (("d1", "fs1"), ("d2", "fs2")):
            self.call("POST", f"/deployments/{did}/scans", {"day": 0, "packages": [{"ecosystem": "heron", "package": "libz", "version": "1.0"}]}, "scanner-token", key)
        self.assertEqual(self.call("POST", "/freezes", {"deployment_id": "d1", "from": 0, "until": 0, "day": 0}, "team-token", "f1")[0], 201)
        status, frozen_plan = self.call("POST", "/plans", {"day": 0, "slots": 1}, "ops-token", "fp1")
        self.assertEqual(status, 201)
        self.assertEqual([u["deployment_id"] for u in frozen_plan["plan"]["upgrades"]], ["d2"])

        # A yank keeps the released version scannable but removes it from plans.
        self.reset(two=True)
        self.release("heron", "libz", "1.0", "rr1"); self.release("heron", "libz", "2.0", "rr2")
        self.call("POST", "/advisories", adv, "feed-token", "aa1")
        for did, key in (("d1", "ss1"), ("d2", "ss2")):
            self.call("POST", f"/deployments/{did}/scans", {"day": 0, "packages": [{"ecosystem": "heron", "package": "libz", "version": "1.0"}]}, "scanner-token", key)
        status, yank = self.call("POST", "/yanks", {"ecosystem": "heron", "package": "libz", "version": "2.0.0", "day": 0}, "feed-token", "y1")
        self.assertEqual(status, 200); self.assertEqual(yank["yank"]["version"], "2.0")
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"ecosystem": "heron", "package": "libz", "version": "2.0"}]}, "scanner-token", "scan-yanked")[0], 200)
        status, plan = self.call("POST", "/plans", {"day": 0, "slots": 1}, "ops-token", "p2")
        self.assertEqual(status, 201); self.assertEqual(plan["plan"]["upgrades"], [])

    def test_dashboard_is_local_and_hides_fleet_until_open(self):
        self.reset()
        status, page = self.call("GET", "/dashboard")
        self.assertEqual(status, 200)
        for testid in ("dashboard-token", "dashboard-open", "dashboard-refresh", "dashboard-error", "summary-day", "summary-open-exposures", "summary-overdue", "summary-exploited-open", "summary-risk", "exposures-ecosystem", "exposures"):
            self.assertIn(f'data-testid="{testid}"', page)
        self.assertIn('id="dashboard-data" hidden', page)
        self.assertNotIn("https://", page); self.assertNotIn("http://", page)
        self.assertEqual(self.call("GET", "/summary", token="wrong")[0], 401)
        self.assertEqual(self.call("GET", "/summary", token="feed-token")[0], 403)

    def test_stage1_import_maps_plain_and_replays_exact_cached_response(self):
        self.reset()
        state = app.legacy_stage1.reset_state({
            "teams": [{"team_id": "t1", "token": "team-token"}],
            "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0, 3]}],
            "feed_token": "feed-token", "scanner_token": "scanner-token", "ops_token": "ops-token"})
        request_body = {"package": "libz", "version": "1.0.0", "day": 0}
        release = dict(request_body)
        state["releases"].append(release); state["sequence"] = 1
        req = {"method": "POST", "path": "/releases", "body": request_body}
        state["idempotency"]["feed\0old-key"] = {"hash": app.idempotency_hash("POST", "/releases", request_body), "status": 201, "body": {"release": release}, "request": req, "sequence": 1}
        envelope = {"format": "exposure-stage-1", "version": 1, "state": state, "sha256": hashlib.sha256(app.json_bytes(state)).hexdigest()}
        self.assertEqual(self.call("POST", "/_test/import", envelope)[0], 204)
        self.assertEqual(self.call("POST", "/releases", request_body, "feed-token", "old-key"), (201, {"release": release}))
        _, dep = self.call("GET", "/deployments/d1", token="team-token")
        self.assertEqual(dep["deployment"]["packages"], [])
        _, exported = self.call("GET", "/_test/export")
        self.assertEqual(exported["state"]["releases"][0]["ecosystem"], "plain")

    def test_stage1_export_migrates_exposure_plan_and_exact_replays(self):
        legacy_dir = tempfile.TemporaryDirectory()
        old_path, old_store = app.legacy_stage1.DB_PATH, app.legacy_stage1.STORE
        server = None
        try:
            app.legacy_stage1.DB_PATH = os.path.join(legacy_dir.name, "stage1.sqlite3")
            app.legacy_stage1.STORE = app.legacy_stage1.Store()
            server = ThreadingHTTPServer(("127.0.0.1", 0), app.legacy_stage1.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
            base = "http://127.0.0.1:%d" % server.server_port

            def legacy_call(method, path, body=None, token=None, key=None):
                data = None if body is None else json.dumps(body).encode()
                headers = {}
                if body is not None: headers["Content-Type"] = "application/json"
                if token: headers["Authorization"] = "Bearer " + token
                if key: headers["Idempotency-Key"] = key
                req = Request(base + path, data=data, headers=headers, method=method)
                with urlopen(req, timeout=2) as resp:
                    raw = resp.read()
                    return resp.status, json.loads(raw) if raw else None

            reset = {"teams": [{"team_id": "t1", "token": "team-token"}],
                "deployments": [{"deployment_id": "d1", "team_id": "t1", "criticality": 3, "windows": [0]}],
                "feed_token": "feed-token", "scanner_token": "scanner-token", "ops_token": "ops-token"}
            self.assertEqual(legacy_call("POST", "/_test/reset", reset)[0], 204)
            for v, key in (("1.0.0", "r1"), ("2.0.0", "r2")):
                self.assertEqual(legacy_call("POST", "/releases", {"package": "libz", "version": v, "day": 0}, "feed-token", key)[0], 201)
            advisory = {"advisory_id": "A1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 75, "likelihood": 50, "day": 0}
            self.assertEqual(legacy_call("POST", "/advisories", advisory, "feed-token", "a1")[0], 201)
            scan = {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}
            self.assertEqual(legacy_call("POST", "/deployments/d1/scans", scan, "scanner-token", "s1")[0], 200)
            plan_request = {"day": 0, "slots": 1}
            plan = legacy_call("POST", "/plans", plan_request, "ops-token", "p1")
            self.assertEqual(plan[0], 201)
            _, exported = legacy_call("GET", "/_test/export")

            self.reset()
            self.assertEqual(self.call("POST", "/_test/import", exported)[0], 204)
            _, exposure = self.call("GET", "/exposures", token="team-token")
            self.assertEqual(exposure["exposures"][0]["ecosystem"], "plain")
            self.assertEqual(self.call("POST", "/plans", plan_request, "ops-token", "p1"), plan)
            _, stage2_export = self.call("GET", "/_test/export")
            self.reset()
            self.assertEqual(self.call("POST", "/_test/import", stage2_export)[0], 204)
            self.assertEqual(self.call("POST", "/deployments/d1/scans", scan, "scanner-token", "s1"), legacy_call("POST", "/deployments/d1/scans", scan, "scanner-token", "s1"))
            self.assertEqual(self.call("POST", "/plans", plan_request, "ops-token", "p1"), plan)
        finally:
            if server is not None:
                server.shutdown(); server.server_close()
            app.legacy_stage1.DB_PATH, app.legacy_stage1.STORE = old_path, old_store
            legacy_dir.cleanup()

    def test_stage2_export_import_round_trip_and_atomic_rejection(self):
        self.reset()
        self.release("crane", "libz", "1.2-1", "r1")
        yank_req = {"ecosystem": "crane", "package": "libz", "version": "1.2-1", "day": 0}
        yank = self.call("POST", "/yanks", yank_req, "feed-token", "y1")
        freeze_req = {"deployment_id": "d1", "from": 0, "until": 3, "day": 0}
        freeze = self.call("POST", "/freezes", freeze_req, "team-token", "f1")
        _, exported = self.call("GET", "/_test/export")
        self.assertEqual(self.call("POST", "/_test/reset", {"teams": [], "deployments": [], "feed_token": "f", "scanner_token": "s", "ops_token": "o"})[0], 204)
        self.assertEqual(self.call("POST", "/_test/import", exported)[0], 204)
        self.assertEqual(self.call("POST", "/yanks", yank_req, "feed-token", "y1"), yank)
        self.assertEqual(self.call("POST", "/freezes", freeze_req, "team-token", "f1"), freeze)
        forged = json.loads(json.dumps(exported)); forged["state"]["releases"][0]["version"] = "1.2-2"
        forged["sha256"] = hashlib.sha256(app.json_bytes(forged["state"])).hexdigest()
        self.assertEqual(self.call("POST", "/_test/import", forged)[0], 422)
        _, current = self.call("GET", "/_test/export")
        self.assertEqual(current["state"], exported["state"])

    def test_stage2_import_preserves_exposures_plans_and_replays(self):
        self.reset()
        self.release("wren", "libz", "1.0.0-rc.1", "r1")
        self.release("wren", "libz", "1.0.0", "r2")
        advisory = {"advisory_id": "A1", "ecosystem": "wren", "package": "libz", "ranges": [{"introduced": "1.0.0-rc.1", "fixed": "1.0.0"}], "severity": 75, "likelihood": 90, "day": 0}
        self.assertEqual(self.call("POST", "/advisories", advisory, "feed-token", "a1")[0], 201)
        scan = {"day": 0, "packages": [{"ecosystem": "wren", "package": "libz", "version": "1.0.0-rc.1"}]}
        self.assertEqual(self.call("POST", "/deployments/d1/scans", scan, "scanner-token", "s1")[0], 200)
        plan_request = {"day": 0, "slots": 1}
        first_plan = self.call("POST", "/plans", plan_request, "ops-token", "p1")
        self.assertEqual(first_plan[0], 201)
        self.assertEqual(first_plan[1]["plan"]["upgrades"][0]["version"], "1.0.0")
        _, before = self.call("GET", "/exposures", token="ops-token")
        _, exported = self.call("GET", "/_test/export")
        self.reset()
        self.assertEqual(self.call("POST", "/_test/import", exported)[0], 204)
        self.assertEqual(self.call("POST", "/plans", plan_request, "ops-token", "p1"), first_plan)
        _, after = self.call("GET", "/exposures", token="ops-token")
        self.assertEqual(after, before)

    def test_stage2_import_rejects_packages_without_a_successful_scan_atomically(self):
        self.reset()
        self.assertEqual(self.release("plain", "ghost", "1.0.0", "valid-ghost-release")[0], 201)
        _, original = self.call("GET", "/_test/export")
        forged = json.loads(json.dumps(original))
        forged["state"]["deployments"]["d1"]["packages"] = {"plain\0ghost": "1.0.0"}
        forged["sha256"] = hashlib.sha256(app.json_bytes(forged["state"])).hexdigest()

        self.assertEqual(self.call("POST", "/_test/import", forged)[0], 422)
        _, after = self.call("GET", "/_test/export")
        self.assertEqual(after["state"], original["state"])

    def test_stage2_import_rejects_plan_upgrade_for_unscanned_unexposed_package_atomically(self):
        self.reset()
        self.assertEqual(self.release("plain", "ghost", "1.0.0", "valid-ghost-release")[0], 201)
        request = {"day": 0, "slots": 1}
        self.assertEqual(self.call("POST", "/plans", request, "ops-token", "plan-key")[0], 201)
        _, original = self.call("GET", "/_test/export")
        forged = json.loads(json.dumps(original))
        upgrade = {"deployment_id": "d1", "ecosystem": "plain", "package": "ghost", "version": "1.0.0"}
        forged["state"]["plans"]["0"]["upgrades"] = [upgrade]
        forged["state"]["idempotency"]["ops\0plan-key"]["body"]["plan"]["upgrades"] = [upgrade]
        forged["sha256"] = hashlib.sha256(app.json_bytes(forged["state"])).hexdigest()

        self.assertEqual(self.call("POST", "/_test/import", forged)[0], 422)
        _, after = self.call("GET", "/_test/export")
        self.assertEqual(after["state"], original["state"])

    def test_stage2_import_rejects_token_request_history_that_does_not_derive_authorization_atomically(self):
        self.reset()
        request = {"role": "feed", "token": "new-feed-token", "day": 0}
        self.assertEqual(self.call("POST", "/tokens", request, "ops-token", "token-issue")[0], 200)
        _, original = self.call("GET", "/_test/export")
        forged = json.loads(json.dumps(original))
        record = forged["state"]["idempotency"]["ops\0token-issue"]
        record["request"]["body"]["token"] = "forged-feed-token"
        record["hash"] = app.idempotency_hash("POST", record["request"]["path"], record["request"]["body"])
        forged["state"]["used_tokens"].append("forged-feed-token")
        forged["sha256"] = hashlib.sha256(app.json_bytes(forged["state"])).hexdigest()

        self.reset()
        _, before = self.call("GET", "/_test/export")
        self.assertEqual(self.call("POST", "/_test/import", forged)[0], 422)
        _, after = self.call("GET", "/_test/export")
        self.assertEqual(after["state"], before["state"])
        body = {"package": "ghost", "version": "1.0.0", "day": 0}
        self.assertEqual(self.call("POST", "/releases", body, "forged-feed-token", "forged-feed")[0], 401)
        self.assertEqual(self.call("POST", "/_test/import", original)[0], 204)
        self.assertEqual(self.call("POST", "/tokens", request, "ops-token", "token-issue"), (200, {"token": {"team_id": "feed", "day": 0}}))
        self.assertEqual(self.call("POST", "/releases", body, "new-feed-token", "valid-feed")[0], 201)

    def test_idempotency_persists_and_accepts_omitted_plain_ecosystem(self):
        self.reset()
        body = {"package": "libz", "version": "1.0.0", "day": 0}
        first = self.call("POST", "/releases", body, "feed-token", "plain-key")
        self.assertEqual(first[0], 201); self.assertEqual(first[1]["release"]["ecosystem"], "plain")
        app.STORE = app.Store()
        self.assertEqual(self.call("POST", "/releases", body, "feed-token", "plain-key"), first)


if __name__ == "__main__":
    unittest.main()
