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
        self.assertEqual(first[1]["release"]["requires"], [])
        app.STORE = app.Store()
        self.assertEqual(self.call("POST", "/releases", body, "feed-token", "plain-key"), first)

    def test_release_requirements_are_validated_and_exposure_via_is_transitive(self):
        self.reset()
        requires = [{"package": "libz", "range": {"introduced": "1.0.0", "fixed": "2.0.0"}}]
        release = self.call("POST", "/releases", {"ecosystem": "wren", "package": "api", "version": "1.0.0", "day": 0, "requires": requires}, "feed-token", "api-release")
        self.assertEqual(release[0], 201)
        self.assertEqual(release[1]["release"]["requires"], requires)
        self.assertEqual(self.call("POST", "/releases", {"ecosystem": "wren", "package": "libz", "version": "1.0.0", "day": 0}, "feed-token", "lib-release")[1]["release"]["requires"], [])
        self.assertEqual(self.call("POST", "/releases", {"ecosystem": "wren", "package": "self", "version": "1.0.0", "day": 0, "requires": [{"package": "self", "range": {"introduced": None, "fixed": None}}]}, "feed-token", "self-release")[0], 422)
        self.assertEqual(self.call("POST", "/releases", {"ecosystem": "wren", "package": "dupe", "version": "1.0.0", "day": 0, "requires": [{"package": "libz", "range": {"introduced": None, "fixed": None}}, {"package": "libz", "range": {"introduced": None, "fixed": None}}]}, "feed-token", "dupe-release")[0], 422)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"ecosystem": "wren", "package": "libz", "version": "1.0.0"}, {"ecosystem": "wren", "package": "api", "version": "1.0.0"}]}, "scanner-token", "via-scan")[0], 200)
        self.assertEqual(self.call("POST", "/advisories", {"ecosystem": "wren", "advisory_id": "W1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 80, "likelihood": 10, "day": 0}, "feed-token", "via-advisory")[0], 201)
        _, exposures = self.call("GET", "/exposures", token="ops-token")
        self.assertEqual(exposures["exposures"][0]["via"], ["api"])
        worker_req = [{"package": "libz", "range": {"introduced": "1.0.0", "fixed": "2.0.0"}}]
        self.assertEqual(self.call("POST", "/releases", {"ecosystem": "wren", "package": "worker", "version": "1.0.0", "day": 1, "requires": worker_req}, "feed-token", "worker-release")[0], 201)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 1, "packages": [{"ecosystem": "wren", "package": "libz", "version": "1.0.0"}, {"ecosystem": "wren", "package": "worker", "version": "1.0.0"}]}, "scanner-token", "via-scan-later")[0], 200)
        _, current = self.call("GET", "/exposures", token="ops-token")
        _, historical = self.call("GET", "/exposures?as_of=0", token="ops-token")
        self.assertEqual(current["exposures"][0]["via"], ["worker"])
        self.assertEqual(historical["exposures"][0]["via"], ["api"])

    def test_joint_upgrade_plan_obeys_dependency_ranges_and_slot_limit(self):
        self.reset()
        def rel(package, value, requirements, key):
            body = {"ecosystem": "wren", "package": package, "version": value, "day": 0}
            if requirements is not None: body["requires"] = requirements
            return self.call("POST", "/releases", body, "feed-token", key)
        below = [{"package": "libz", "range": {"introduced": None, "fixed": "1.1.0"}}]
        at_least = [{"package": "libz", "range": {"introduced": "1.1.0", "fixed": None}}]
        worker_range = [{"package": "libz", "range": {"introduced": "1.1.0", "fixed": "2.0.0"}}]
        for package, value, requirements, key in (
            ("libz", "1.0.0", None, "lib-old"), ("libz", "1.1.0", None, "lib-fix"),
            ("libz", "2.0.0", None, "lib-too-new"), ("api", "1.0.0", below, "api-old"),
            ("api", "2.0.0", at_least, "api-new"), ("worker", "1.0.0", below, "worker-old"),
            ("worker", "2.0.0", worker_range, "worker-new")):
            self.assertEqual(rel(package, value, requirements, key)[0], 201)
        scan = [{"ecosystem": "wren", "package": pkg, "version": "1.0.0"} for pkg in ("api", "libz", "worker")]
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 0, "packages": scan}, "scanner-token", "joint-scan")[0], 200)
        self.assertEqual(self.call("POST", "/advisories", {"ecosystem": "wren", "advisory_id": "W2", "package": "libz", "ranges": [{"introduced": None, "fixed": "1.1.0"}], "severity": 90, "likelihood": 10, "day": 0}, "feed-token", "joint-advisory")[0], 201)
        _, two = self.call("POST", "/plans", {"day": 0, "slots": 2}, "ops-token", "joint-plan-two")
        self.assertEqual(two["plan"]["upgrades"], [])

        self.reset()
        for package, value, requirements, key in (
            ("libz", "1.0.0", None, "lib-old-3"), ("libz", "1.1.0", None, "lib-fix-3"),
            ("libz", "2.0.0", None, "lib-new-3"), ("api", "1.0.0", below, "api-old-3"),
            ("api", "2.0.0", at_least, "api-new-3"), ("worker", "1.0.0", below, "worker-old-3"),
            ("worker", "2.0.0", worker_range, "worker-new-3")):
            self.assertEqual(rel(package, value, requirements, key)[0], 201)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 0, "packages": scan}, "scanner-token", "joint-scan-3")[0], 200)
        self.assertEqual(self.call("POST", "/advisories", {"ecosystem": "wren", "advisory_id": "W2", "package": "libz", "ranges": [{"introduced": None, "fixed": "1.1.0"}], "severity": 90, "likelihood": 10, "day": 0}, "feed-token", "joint-advisory-3")[0], 201)
        _, three = self.call("POST", "/plans", {"day": 0, "slots": 3}, "ops-token", "joint-plan-three")
        self.assertEqual({(u["package"], u["version"]) for u in three["plan"]["upgrades"]}, {("api", "2.0.0"), ("libz", "1.1.0"), ("worker", "2.0.0")})

    def test_as_of_reconstructs_deployment_exposure_and_summary(self):
        self.reset()
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "1.0.0", "day": 0}, "feed-token", "hist-old")[0], 201)
        self.assertEqual(self.call("POST", "/releases", {"package": "libz", "version": "2.0.0", "day": 0}, "feed-token", "hist-new")[0], 201)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}, "scanner-token", "hist-scan-old")[0], 200)
        self.assertEqual(self.call("POST", "/advisories", {"advisory_id": "H1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 90, "likelihood": 1, "day": 0}, "feed-token", "hist-advisory")[0], 201)
        self.assertEqual(self.call("POST", "/advisories/H1/exploited", {"day": 1}, "feed-token", "hist-exploit")[0], 200)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 2, "packages": [{"package": "libz", "version": "2.0.0"}]}, "scanner-token", "hist-scan-new")[0], 200)
        _, current = self.call("GET", "/deployments/d1?as_of=1", token="ops-token")
        self.assertEqual(current["deployment"]["last_scan_day"], 0)
        self.assertEqual(current["deployment"]["packages"][0]["version"], "1.0.0")
        _, exposures = self.call("GET", "/exposures?as_of=1", token="ops-token")
        self.assertEqual(len(exposures["exposures"]), 1)
        self.assertTrue(exposures["exposures"][0]["exploited"])
        _, summary = self.call("GET", "/summary?as_of=1", token="ops-token")
        self.assertEqual((summary["day"], summary["open_exposures"], summary["risk"]), (1, 1, 2700))
        _, summary_closed = self.call("GET", "/summary?as_of=2", token="ops-token")
        self.assertEqual((summary_closed["day"], summary_closed["open_exposures"], summary_closed["risk"]), (2, 0, 0))
        self.assertEqual(self.call("GET", "/summary?as_of=3", token="ops-token")[0], 422)
        self.assertEqual(self.call("GET", "/exposures?limit=bad&as_of=bad", token="ops-token")[0], 422)

    def test_stage3_import_preserves_cached_response_and_sets_historical_floor(self):
        self.reset()
        body = {"package": "libz", "version": "1.0.0", "day": 2}
        original_response = self.call("POST", "/releases", body, "feed-token", "legacy-release")
        self.assertEqual(original_response[0], 201)
        _, document = self.call("GET", "/_test/export")
        stage3 = json.loads(json.dumps(document))
        stage3["format"] = "exposure-stage-3"
        stage3["state"]["format"] = 3
        stage3["state"].pop("advisory_history", None)
        stage3["state"].pop("acceptances", None)
        stage3["state"].pop("import_floor_sequence", None)
        stage3["sha256"] = hashlib.sha256(app.json_bytes(stage3["state"])).hexdigest()
        app.validate_export_state(app.upgrade_stage3_state(stage3["state"]))

        self.reset()
        self.assertEqual(self.call("POST", "/_test/import", stage3)[0], 204)
        stale_scan = self.call("POST", "/deployments/d1/scans", {"day": 1, "packages": []}, "scanner-token", "legacy-stale-scan")
        self.assertEqual((stale_scan[0], stale_scan[1]["error"]["code"]), (409, "stale_time"))
        self.assertEqual(self.call("GET", "/summary?as_of=1", token="ops-token")[0], 422)
        self.assertEqual(self.call("GET", "/summary?as_of=1&known=1", token="ops-token")[0], 422)
        self.assertEqual(self.call("GET", "/exposures?as_of=1&known=1", token="ops-token")[0], 422)
        self.assertEqual(self.call("GET", "/summary?as_of=2", token="ops-token")[0], 200)
        _, stage4 = self.call("GET", "/_test/export")
        self.assertEqual(self.call("POST", "/_test/import", stage4)[0], 204)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 1, "packages": []}, "scanner-token", "legacy-stale-scan"), stale_scan)
        self.assertEqual(self.call("POST", "/releases", body, "feed-token", "legacy-release"), original_response)

    def test_stage3_import_rejects_forged_successful_underfloor_scan_history(self):
        self.reset()
        self.assertEqual(self.call("POST", "/releases", {
            "package": "libz", "version": "1.0.0", "day": 2}, "feed-token", "floor-release")[0], 201)
        _, stage3 = self.call("GET", "/_test/export")
        stage3 = json.loads(json.dumps(stage3))
        stage3["format"] = "exposure-stage-3"
        stage3["state"]["format"] = 3
        stage3["state"].pop("advisory_history", None)
        stage3["state"].pop("acceptances", None)
        stage3["state"].pop("import_floor_sequence", None)
        stage3["sha256"] = hashlib.sha256(app.json_bytes(stage3["state"])).hexdigest()

        self.reset()
        self.assertEqual(self.call("POST", "/_test/import", stage3)[0], 204)
        _, before = self.call("GET", "/_test/export")
        forged = json.loads(json.dumps(before))
        state = forged["state"]
        path = "/deployments/d1/scans"
        body = {"day": 1, "packages": []}
        route, ids, _, _ = app.Handler.route(None, path, "POST")
        status, response = app.Handler.mutate(
            None, route, "scanner", ids, body, state, enforce_import_floor=False)
        self.assertEqual(status, 200)
        sequence = state["sequence"] + 1
        key = "scanner\0forged-underfloor-scan"
        state["sequence"] = sequence
        state["idempotency"][key] = {
            "hash": app.idempotency_hash("POST", path, body), "status": status,
            "body": response, "request": {"method": "POST", "path": path, "body": body},
            "sequence": sequence,
        }
        forged["sha256"] = hashlib.sha256(app.json_bytes(state)).hexdigest()

        self.assertEqual(self.call("POST", "/_test/import", forged)[0], 422)
        _, after = self.call("GET", "/_test/export")
        self.assertEqual(after["state"], before["state"])

    def test_stage3_import_then_stage4_revision_reexports_valid_history(self):
        self.reset()
        self.release("plain", "libz", "1.0.0", "s3r1")
        self.release("plain", "libz", "2.0.0", "s3r2")
        self.call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}, "scanner-token", "s3scan")
        self.call("POST", "/advisories", {"advisory_id": "S3A", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 75, "likelihood": 10, "day": 0}, "feed-token", "s3adv")
        _, document = self.call("GET", "/_test/export")
        stage3 = json.loads(json.dumps(document))
        stage3["format"] = "exposure-stage-3"; stage3["state"]["format"] = 3
        stage3["state"].pop("advisory_history", None); stage3["state"].pop("acceptances", None)
        stage3["state"].pop("import_floor_sequence", None)
        for dep in stage3["state"]["deployments"].values():
            for scan in dep["scan_history"]: scan.pop("sequence", None)
        for advisory in stage3["state"]["advisories"].values():
            advisory.pop("amended_day", None); advisory.pop("withdrawn_day", None)
        for rec in stage3["state"]["idempotency"].values():
            response_adv = rec["body"].get("advisory")
            if isinstance(response_adv, dict):
                response_adv.pop("amended_day", None); response_adv.pop("withdrawn_day", None)
        stage3["sha256"] = hashlib.sha256(app.json_bytes(stage3["state"])).hexdigest()
        app.legacy_stage3.validate_export_state(stage3["state"])

        self.reset()
        self.assertEqual(self.call("POST", "/_test/import", stage3)[0], 204)
        amendment_body = {"day": 1, "severity": 85}
        amendment = self.call("POST", "/advisories/S3A/amendments", amendment_body, "feed-token", "s3-import-amend")
        self.assertEqual(amendment[0], 200)
        _, exported = self.call("GET", "/_test/export")
        self.reset()
        self.assertEqual(self.call("POST", "/_test/import", exported)[0], 204)
        self.assertEqual(self.call("POST", "/advisories/S3A/amendments", amendment_body, "feed-token", "s3-import-amend"), amendment)

    def test_malformed_stage2_import_is_rejected_atomically(self):
        self.reset()
        body = {"package": "libz", "version": "1.0.0", "day": 0}
        self.assertEqual(self.call("POST", "/releases", body, "feed-token", "malformed-source")[0], 201)
        _, document = self.call("GET", "/_test/export")
        legacy = json.loads(json.dumps(document))
        legacy["format"] = "exposure-stage-2"
        legacy["state"]["format"] = 2
        legacy["state"].pop("as_of_floor", None)
        for deployment in legacy["state"]["deployments"].values(): deployment.pop("scan_history", None)
        for release in legacy["state"]["releases"]: release.pop("requires", None)
        legacy["state"]["idempotency"]["feed\0malformed-source"]["body"]["release"].pop("requires", None)
        legacy["state"]["idempotency"]["feed\0malformed-source"]["request"]["path"] = None
        legacy["sha256"] = hashlib.sha256(app.json_bytes(legacy["state"])).hexdigest()
        self.reset()
        _, before = self.call("GET", "/_test/export")
        self.assertEqual(self.call("POST", "/_test/import", legacy)[0], 422)
        _, after = self.call("GET", "/_test/export")
        self.assertEqual(after["state"], before["state"])

    def test_amendment_withdrawal_and_late_exploit_follow_as_of_and_known(self):
        self.reset()
        self.assertEqual(self.release("plain", "libz", "1.0.0", "am-r1")[0], 201)
        self.assertEqual(self.release("plain", "libz", "2.0.0", "am-r2")[0], 201)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}, "scanner-token", "am-scan")[0], 200)
        adv = {"advisory_id": "AM1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 75, "likelihood": 10, "day": 0}
        self.assertEqual(self.call("POST", "/advisories", adv, "feed-token", "am-pub")[0], 201)
        amended = self.call("POST", "/advisories/AM1/amendments", {"day": 2, "severity": 95}, "feed-token", "am-amend")
        self.assertEqual(amended[0], 200)
        self.assertEqual(self.call("POST", "/advisories/AM1/exploited", {"day": 4, "since": 1}, "feed-token", "am-exploit")[0], 200)
        _, before_exploit_known = self.call("GET", "/summary?as_of=1&known=1", token="ops-token")
        _, after_exploit_known = self.call("GET", "/summary?as_of=1&known=4", token="ops-token")
        self.assertEqual(before_exploit_known["risk"], 225)
        self.assertEqual(after_exploit_known["risk"], 2250)
        _, old_fix = self.call("GET", "/exposures?as_of=1", token="ops-token")
        _, new_fix = self.call("GET", "/exposures?as_of=2", token="ops-token")
        self.assertEqual(old_fix["exposures"][0]["fix_by"], 30)
        self.assertEqual(new_fix["exposures"][0]["fix_by"], 7)
        withdrawn = self.call("POST", "/advisories/AM1/withdrawal", {"day": 5}, "feed-token", "am-withdraw")
        self.assertEqual(withdrawn[0], 200)
        self.assertEqual(self.call("GET", "/exposures", token="ops-token")[1]["exposures"], [])
        self.assertEqual(len(self.call("GET", "/exposures?as_of=4", token="ops-token")[1]["exposures"]), 1)
        self.assertEqual(self.call("POST", "/advisories/AM1/amendments", {"day": 5, "severity": 80}, "feed-token", "am-after-withdraw")[0], 409)

    def test_late_scan_updates_past_and_preserves_latest_scan(self):
        self.reset()
        for v, key in (("1.0.0", "late-r1"), ("2.0.0", "late-r2")):
            self.assertEqual(self.release("plain", "libz", v, key)[0], 201)
        adv = {"advisory_id": "L1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 80, "likelihood": 10, "day": 0}
        self.assertEqual(self.call("POST", "/advisories", adv, "feed-token", "late-adv")[0], 201)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 10, "packages": [{"package": "libz", "version": "2.0.0"}]}, "scanner-token", "late-s10")[0], 200)
        self.assertEqual(self.call("POST", "/advisories/L1/exploited", {"day": 20}, "feed-token", "late-day20")[0], 200)
        accepted = self.call("POST", "/deployments/d1/scans", {"day": 6, "packages": [{"package": "libz", "version": "1.0.0"}]}, "scanner-token", "late-s6")
        self.assertEqual(accepted[0], 200)
        self.assertEqual(accepted[1]["deployment"]["last_scan_day"], 10)
        self.assertEqual(accepted[1]["deployment"]["packages"][0]["version"], "2.0.0")
        self.assertEqual(len(self.call("GET", "/exposures?as_of=7", token="ops-token")[1]["exposures"]), 1)
        self.assertEqual(self.call("GET", "/exposures?as_of=7&known=10", token="ops-token")[1]["exposures"], [])
        too_old = self.call("POST", "/deployments/d1/scans", {"day": 5, "packages": []}, "scanner-token", "late-s5")
        self.assertEqual((too_old[0], too_old[1]["error"]["code"]), (409, "stale_time"))
        _, exported = self.call("GET", "/_test/export")
        self.reset()
        self.assertEqual(self.call("POST", "/_test/import", exported)[0], 204)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 6, "packages": [{"package": "libz", "version": "1.0.0"}]}, "scanner-token", "late-s6")[1]["deployment"]["last_scan_day"], 10)
        self.assertEqual(len(self.call("GET", "/exposures?as_of=7", token="ops-token")[1]["exposures"]), 1)

    def test_acceptance_zeroes_risk_overdue_and_plan_candidate(self):
        self.reset()
        for v, key in (("1.0.0", "acc-r1"), ("2.0.0", "acc-r2")):
            self.assertEqual(self.release("plain", "libz", v, key)[0], 201)
        adv = {"advisory_id": "ACC1", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 95, "likelihood": 10, "day": 0}
        self.assertEqual(self.call("POST", "/advisories", adv, "feed-token", "acc-adv")[0], 201)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}, "scanner-token", "acc-scan")[0], 200)
        accepted = self.call("POST", "/acceptances", {"deployment_id": "d1", "advisory_id": "ACC1", "until": 1, "day": 0}, "team-token", "acc-key")
        self.assertEqual(accepted, self.call("POST", "/acceptances", {"deployment_id": "d1", "advisory_id": "ACC1", "until": 1, "day": 0}, "team-token", "acc-key"))
        exposure = self.call("GET", "/exposures", token="ops-token")[1]["exposures"][0]
        self.assertEqual(exposure["accepted_until"], 1)
        self.assertFalse(exposure["overdue"])
        self.assertEqual(self.call("GET", "/summary", token="ops-token")[1]["risk"], 0)
        plan = self.call("POST", "/plans", {"day": 0, "slots": 1}, "ops-token", "acc-plan")
        self.assertEqual(plan[1]["plan"]["upgrades"], [])

    def test_stage4_export_import_replays_revision_acceptance_and_late_history(self):
        self.reset()
        self.assertEqual(self.release("plain", "libz", "1.0.0", "s4-r1")[0], 201)
        self.assertEqual(self.release("plain", "libz", "2.0.0", "s4-r2")[0], 201)
        self.assertEqual(self.call("POST", "/deployments/d1/scans", {"day": 0, "packages": [{"package": "libz", "version": "1.0.0"}]}, "scanner-token", "s4-scan")[0], 200)
        adv = {"advisory_id": "S4A", "package": "libz", "ranges": [{"introduced": "1.0.0", "fixed": "2.0.0"}], "severity": 75, "likelihood": 10, "day": 0}
        self.assertEqual(self.call("POST", "/advisories", adv, "feed-token", "s4-pub")[0], 201)
        amendment = self.call("POST", "/advisories/S4A/amendments", {"day": 2, "severity": 95}, "feed-token", "s4-amend")
        exploit = self.call("POST", "/advisories/S4A/exploited", {"day": 4, "since": 1}, "feed-token", "s4-exploit")
        acceptance = self.call("POST", "/acceptances", {"deployment_id": "d1", "advisory_id": "S4A", "until": 8, "day": 4}, "team-token", "s4-accept")
        self.assertEqual((amendment[0], exploit[0], acceptance[0]), (200, 200, 201))
        _, exported = self.call("GET", "/_test/export")
        self.reset()
        self.assertEqual(self.call("POST", "/_test/import", exported)[0], 204)
        self.assertEqual(self.call("POST", "/advisories/S4A/amendments", {"day": 2, "severity": 95}, "feed-token", "s4-amend"), amendment)
        self.assertEqual(self.call("POST", "/advisories/S4A/exploited", {"day": 4, "since": 1}, "feed-token", "s4-exploit"), exploit)
        self.assertEqual(self.call("POST", "/acceptances", {"deployment_id": "d1", "advisory_id": "S4A", "until": 8, "day": 4}, "team-token", "s4-accept"), acceptance)
        self.assertEqual(self.call("GET", "/exposures?as_of=4", token="ops-token")[1]["exposures"][0]["accepted_until"], 8)

    def test_stage4_import_rejects_acceptance_without_request_history(self):
        self.reset()
        _, exported = self.call("GET", "/_test/export")
        forged = json.loads(json.dumps(exported))
        forged["state"]["acceptances"].append({"deployment_id": "d1", "advisory_id": "ghost", "from": 0, "until": 99})
        forged["sha256"] = hashlib.sha256(app.json_bytes(forged["state"])).hexdigest()
        _, before = self.call("GET", "/_test/export")
        self.assertEqual(self.call("POST", "/_test/import", forged)[0], 422)
        self.assertEqual(self.call("GET", "/_test/export")[1]["state"], before["state"])

    def test_known_validation_follows_as_of(self):
        self.reset()
        self.assertEqual(self.call("GET", "/summary?as_of=bogus&known=bogus", token="ops-token")[1]["error"]["code"], "validation_failed")
        self.assertEqual(self.call("GET", "/summary?known=0", token="ops-token")[0], 422)


if __name__ == "__main__":
    unittest.main()
