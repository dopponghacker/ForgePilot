import hashlib
import json
import os
import re
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


DB_PATH = os.environ.get("EXPOSURE_DB", "/data/exposure.sqlite3")
VERSION_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
KEY_RE = re.compile(r"^.{1,200}$", re.S)
DB_LOCK = threading.RLock()


class ApiError(Exception):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def fail(status, code, message):
    raise ApiError(status, code, message)


def err_validation():
    fail(422, "validation_failed", "The request is invalid.")


def obj(value, allowed, required=()):
    if not isinstance(value, dict) or any(k not in allowed for k in value) or any(k not in value for k in required):
        err_validation()
    return value


def integer(value, low, high=None):
    if isinstance(value, bool) or not isinstance(value, int) or value < low or (high is not None and value > high):
        err_validation()
    return value


def string(value, nonempty=True):
    if not isinstance(value, str) or (nonempty and not value):
        err_validation()
    return value


def version(value):
    if not isinstance(value, str):
        err_validation()
    m = VERSION_RE.fullmatch(value)
    if not m:
        err_validation()
    return tuple(map(int, m.groups()))


def named(value, pattern):
    value = string(value)
    if not pattern.fullmatch(value):
        err_validation()
    return value


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def idempotency_hash(method, path, body):
    return hashlib.sha256(method.encode() + b"\0" + path.encode() + b"\0" + json_bytes(body)).hexdigest()


def fresh_state():
    return {"format": 1, "day": 0, "teams": {}, "deployments": {}, "role_tokens": {},
            "used_tokens": [], "releases": [], "advisories": {}, "exposures": [],
            "plans": {}, "idempotency": {}, "sequence": 0}


class Store:
    def __init__(self):
        os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
        conn = self.connect()
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE IF NOT EXISTS state (id INTEGER PRIMARY KEY CHECK(id=1), payload BLOB NOT NULL)")
        if conn.execute("SELECT 1 FROM state WHERE id=1").fetchone() is None:
            conn.execute("INSERT INTO state(id,payload) VALUES(1,?)", (json_bytes(fresh_state()),))
        conn.close()

    def connect(self):
        conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def transaction(self, write=False):
        return Transaction(self, write)


class Transaction:
    def __init__(self, store, write):
        self.store, self.write = store, write

    def __enter__(self):
        self.conn = self.store.connect()
        self.conn.execute("BEGIN IMMEDIATE" if self.write else "BEGIN")
        self.state = json.loads(self.conn.execute("SELECT payload FROM state WHERE id=1").fetchone()[0])
        return self

    def commit(self):
        if self.write:
            self.conn.execute("UPDATE state SET payload=? WHERE id=1", (json_bytes(self.state),))
        self.conn.execute("COMMIT")

    def __exit__(self, typ, value, tb):
        try:
            if typ is None:
                self.commit()
            else:
                self.conn.execute("ROLLBACK")
        finally:
            self.conn.close()


STORE = None


class ExposureHTTPServer(ThreadingHTTPServer):
    request_queue_size = 128
    daemon_threads = True


def inside(v, ranges):
    for r in ranges:
        lo = version(r["introduced"]) if r["introduced"] is not None else None
        hi = version(r["fixed"]) if r["fixed"] is not None else None
        vv = version(v)
        if (lo is None or vv >= lo) and (hi is None or vv < hi):
            return True
    return False


def severity_days(sev):
    return 7 if sev >= 90 else 30 if sev >= 70 else 90 if sev >= 40 else 180


def active_exposure(state, did, aid):
    for e in reversed(state["exposures"]):
        if e["deployment_id"] == did and e["advisory_id"] == aid and e["closed_day"] is None:
            return e
    return None


def reconcile(state, did, day):
    dep = state["deployments"][did]
    for aid, advisory in state["advisories"].items():
        current = dep["packages"].get(advisory["package"])
        is_open = current is not None and inside(current, advisory["ranges"])
        existing = active_exposure(state, did, aid)
        if existing and not is_open:
            existing["closed_day"] = day
        elif existing and is_open:
            existing["version"] = current
        elif is_open:
            state["exposures"].append({"deployment_id": did, "advisory_id": aid,
                "package": advisory["package"], "version": current, "opened_day": day,
                "fix_by": day + severity_days(advisory["severity"]), "closed_day": None})


def exposure_view(state, e):
    a = state["advisories"][e["advisory_id"]]
    return {"deployment_id": e["deployment_id"], "advisory_id": e["advisory_id"],
            "package": e["package"], "version": e["version"], "opened_day": e["opened_day"],
            "fix_by": e["fix_by"], "exploited": a["exploited_day"] is not None,
            "overdue": state["day"] > e["fix_by"]}


def windows_valid(w):
    if not isinstance(w, list) or not w or any(isinstance(x, bool) or not isinstance(x, int) or x < 0 or x > 6 for x in w) or len(set(w)) != len(w):
        err_validation()
    return sorted(w)


def reset_state(body):
    b = obj(body, {"teams", "deployments", "feed_token", "scanner_token", "ops_token"},
            {"teams", "deployments", "feed_token", "scanner_token", "ops_token"})
    if not isinstance(b["teams"], list) or not isinstance(b["deployments"], list):
        err_validation()
    st = fresh_state()
    tokens = set()
    ids = set()
    for x in b["teams"]:
        x = obj(x, {"team_id", "token"}, {"team_id", "token"})
        tid, tok = named(x["team_id"], ID_RE), string(x["token"])
        if tid in ids or tok in tokens:
            err_validation()
        ids.add(tid)
        st["teams"][tid] = {"token": tok}
        tokens.add(tok)
    for role in ("feed", "scanner", "ops"):
        tok = string(b[f"{role}_token"])
        if tok in tokens:
            err_validation()
        tokens.add(tok)
        st["role_tokens"][role] = tok
    st["used_tokens"] = sorted(tokens)
    for x in b["deployments"]:
        x = obj(x, {"deployment_id", "team_id", "criticality", "windows"}, {"deployment_id", "team_id", "criticality", "windows"})
        did, tid = named(x["deployment_id"], ID_RE), named(x["team_id"], ID_RE)
        c = integer(x["criticality"], 1, 5)
        w = windows_valid(x["windows"])
        if did in ids or tid not in st["teams"]:
            err_validation()
        ids.add(did)
        st["deployments"][did] = {"deployment_id": did, "team_id": tid, "criticality": c,
            "windows": w, "packages": {}, "last_scan_day": None,
            "history": [{"day": 0, "criticality": c, "windows": w}]}
    return st


def deployment_view(dep):
    return {"deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
            "criticality": dep["criticality"], "windows": dep["windows"],
            "packages": [{"package": p, "version": v} for p, v in sorted(dep["packages"].items())],
            "last_scan_day": dep["last_scan_day"]}


def require_keys_header(h):
    key = h.get("Idempotency-Key")
    if key is None or not KEY_RE.fullmatch(key):
        err_validation()
    return key


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ExposureStage1"

    def log_message(self, fmt, *args):
        return

    def respond(self, status, value=None, headers=None):
        data = b"" if value is None else json_bytes(value)
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        if value is not None:
            self.send_header("Content-Type", "application/json; charset=utf-8")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if data:
            self.wfile.write(data)

    def read_body(self):
        try:
            n = int(self.headers.get("Content-Length", "-1"))
        except ValueError:
            err_validation()
        if n < 0 or n > 10_000_000:
            err_validation()
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            err_validation()

    def do_GET(self):
        self.dispatch()

    def do_POST(self):
        self.dispatch()

    def do_PUT(self):
        self.dispatch()

    def dispatch(self):
        try:
            self._handle()
        except ApiError as e:
            self.respond(e.status, {"error": {"code": e.code, "message": e.message}})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            self.respond(500, {"error": {"code": "internal_error", "message": "Internal server error."}})

    def _handle(self):
        parsed = urlsplit(self.path)
        path, method = parsed.path, self.command
        if method == "GET" and path == "/health":
            self.respond(200, {"status": "ok"})
            return
        if path.startswith("/_test/"):
            self.test_route(path, method)
            return
        route, path_ids, allowed, required = self.route(path, method)
        if route is None:
            fail(404, "not_found", "The requested resource was not found.")
        caller = self.authenticate(allowed)
        for k, value in path_ids.items():
            path_ids[k] = named(value, ID_RE)
        with STORE.transaction(False) as tx:
            for key, value in path_ids.items():
                if key == "deployment_id" and value not in tx.state["deployments"]:
                    fail(404, "not_found", "The requested resource was not found.")
                if key == "advisory_id" and value not in tx.state["advisories"]:
                    fail(404, "not_found", "The requested resource was not found.")
                if key == "team_id" and value not in tx.state["teams"]:
                    fail(404, "not_found", "The requested resource was not found.")
                if key == "deployment_id" and caller.startswith("team:") and tx.state["deployments"][value]["team_id"] != caller[5:]:
                    fail(404, "not_found", "The requested resource was not found.")
        body = self.read_body() if method in ("POST", "PUT") else None
        self.validate_body(route, body)
        if route in ("get_deployment", "get_advisory", "get_summary", "get_exposures"):
            self.read_route(route, caller, path_ids, parsed.query)
            return
        key = require_keys_header(self.headers) if route not in ("reset",) else None
        req_hash = idempotency_hash(method, path, body)
        reply = None
        with STORE.transaction(True) as tx:
            state = tx.state
            idem_key = caller + "\0" + key if key is not None else None
            if idem_key and idem_key in state["idempotency"]:
                old = state["idempotency"][idem_key]
                if old["hash"] != req_hash:
                    fail(409, "idempotency_key_reuse", "The idempotency key was already used for another request.")
                reply = (old["status"], old["body"])
            else:
                try:
                    status, response = self.mutate(route, caller, path_ids, body, state)
                except ApiError as e:
                    status, response = e.status, {"error": {"code": e.code, "message": e.message}}
                if status in (200, 201) and isinstance(body, dict) and isinstance(body.get("day"), int) and not isinstance(body.get("day"), bool):
                    state["day"] = max(state["day"], body["day"])
                if idem_key:
                    state["sequence"] += 1
                    state["idempotency"][idem_key] = {
                        "hash": req_hash, "status": status, "body": response,
                        "request": {"method": method, "path": path, "body": body},
                        "sequence": state["sequence"],
                    }
                reply = (status, response)
        self.respond(*reply)

    def validate_body(self, route, b):
        if route == "release":
            b = obj(b, {"package", "version", "day"}, {"package", "version", "day"})
            named(b["package"], NAME_RE); version(b["version"]); integer(b["day"], 0)
        elif route == "advisory":
            b = obj(b, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"}, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
            named(b["advisory_id"], ID_RE); named(b["package"], NAME_RE); integer(b["day"], 0)
            if not isinstance(b["ranges"], list) or not 1 <= len(b["ranges"]) <= 10: err_validation()
            for r in b["ranges"]:
                r = obj(r, {"introduced", "fixed"}, {"introduced", "fixed"})
                lo, hi = r["introduced"], r["fixed"]
                if lo is not None: version(lo)
                if hi is not None: version(hi)
                if lo is not None and hi is not None and version(lo) >= version(hi): err_validation()
            integer(b["severity"], 0, 100); integer(b["likelihood"], 0, 1000)
        elif route in ("exploit",):
            b = obj(b, {"day"}, {"day"}); integer(b["day"], 0)
        elif route == "scan":
            b = obj(b, {"day", "packages"}, {"day", "packages"}); integer(b["day"], 0)
            if not isinstance(b["packages"], list): err_validation()
            seen = set()
            for x in b["packages"]:
                x = obj(x, {"package", "version"}, {"package", "version"})
                p = named(x["package"], NAME_RE); version(x["version"])
                if p in seen: err_validation()
                seen.add(p)
        elif route == "change":
            b = obj(b, {"day", "criticality", "windows"}, {"day"}); integer(b["day"], 0)
            if "criticality" not in b and "windows" not in b: err_validation()
            if "criticality" in b: integer(b["criticality"], 1, 5)
            if "windows" in b: windows_valid(b["windows"])
        elif route == "tokens":
            b = obj(b, {"team_id", "role", "feed", "scanner", "token", "day"}, {"token", "day"})
            string(b["token"]); integer(b["day"], 0)
            selectors = [k for k in ("team_id", "role", "feed", "scanner") if k in b]
            if len(selectors) != 1: err_validation()
            sel = selectors[0]
            if sel == "team_id": named(b[sel], ID_RE)
            elif sel == "role":
                if not isinstance(b[sel], str) or b[sel] not in ("feed", "scanner"): err_validation()
            elif b[sel] is not True: err_validation()
        elif route == "plan":
            b = obj(b, {"day", "slots"}, {"day", "slots"}); integer(b["day"], 0); integer(b["slots"], 0, 1000)

    def route(self, path, method):
        if method == "POST" and path == "/tokens": return "tokens", {}, ("ops",), True
        if method == "POST" and path == "/releases": return "release", {}, ("feed",), True
        if method == "POST" and path == "/advisories": return "advisory", {}, ("feed",), True
        if method == "GET" and path == "/summary": return "get_summary", {}, ("ops",), False
        if method == "GET" and path == "/exposures": return "get_exposures", {}, ("ops", "team"), False
        if method == "POST" and path == "/plans": return "plan", {}, ("ops",), True
        m = re.fullmatch(r"/advisories/([^/]+)(?:/(exploited))?", path)
        if m:
            aid = m.group(1)
            if method == "GET" and not m.group(2): return "get_advisory", {"advisory_id": aid}, ("ops",), False
            if method == "POST" and m.group(2): return "exploit", {"advisory_id": aid}, ("feed",), True
        m = re.fullmatch(r"/deployments/([^/]+)(?:/(scans|changes))?", path)
        if m:
            did = m.group(1)
            if method == "GET" and not m.group(2): return "get_deployment", {"deployment_id": did}, ("ops", "team"), False
            if method == "POST" and m.group(2) == "scans": return "scan", {"deployment_id": did}, ("scanner",), True
            if method == "POST" and m.group(2) == "changes": return "change", {"deployment_id": did}, ("ops",), True
        return None, {}, (), False

    def authenticate(self, allowed):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer ") or not auth[7:]:
            fail(401, "unauthenticated", "A valid bearer token is required.")
        token = auth[7:]
        with STORE.transaction(False) as tx:
            caller = None
            for role, current in tx.state["role_tokens"].items():
                if current == token: caller = role
            for tid, record in tx.state["teams"].items():
                if record["token"] == token: caller = "team:" + tid
        role = caller.split(":", 1)[0] if caller else None
        if role is None: fail(401, "unauthenticated", "A valid bearer token is required.")
        if role not in allowed: fail(403, "forbidden", "This caller is not allowed to perform this operation.")
        return caller

    def test_route(self, path, method):
        if method == "POST" and path == "/_test/reset":
            body = self.read_body()
            st = reset_state(body)
            with STORE.transaction(True) as tx:
                tx.state = st
            self.respond(204)
        elif method == "GET" and path == "/_test/export":
            with STORE.transaction(False) as tx: st = tx.state
            self.respond(200, {"format": "exposure-stage-1", "version": 1, "state": st,
                               "sha256": hashlib.sha256(json_bytes(st)).hexdigest()})
        elif method == "POST" and path == "/_test/import":
            body = self.read_body()
            b = obj(body, {"format", "version", "state", "sha256"}, {"format", "version", "state", "sha256"})
            if b["format"] != "exposure-stage-1" or b["version"] != 1 or not isinstance(b["state"], dict): err_validation()
            if b["sha256"] != hashlib.sha256(json_bytes(b["state"])).hexdigest(): err_validation()
            validate_export_state(b["state"])
            with STORE.transaction(True) as tx: tx.state = b["state"]
            self.respond(204)
        else:
            fail(404, "not_found", "The requested resource was not found.")

    def read_route(self, route, caller, ids, query):
        with STORE.transaction(False) as tx:
            s = tx.state
            if route == "get_deployment":
                self.respond(200, {"deployment": deployment_view(s["deployments"][ids["deployment_id"]])})
            elif route == "get_advisory":
                self.respond(200, {"advisory": s["advisories"][ids["advisory_id"]]})
            elif route == "get_summary":
                open_es = [e for e in s["exposures"] if e["closed_day"] is None]
                overdue = sum(s["day"] > e["fix_by"] for e in open_es)
                exploited = sum(s["advisories"][e["advisory_id"]]["exploited_day"] is not None for e in open_es)
                risk = 0
                for e in open_es:
                    d = s["deployments"][e["deployment_id"]]
                    crit = d["history"][0]["criticality"]
                    for h in d["history"]:
                        if h["day"] <= s["day"]: crit = h["criticality"]
                    a = s["advisories"][e["advisory_id"]]
                    risk += crit * a["severity"] * (10 if a["exploited_day"] is not None and a["exploited_day"] <= s["day"] else 1) * (5 if s["day"] > e["fix_by"] else 1)
                self.respond(200, {"day": s["day"], "open_exposures": len(open_es), "overdue": overdue, "exploited_open": exploited, "risk": risk})
            else:
                self.exposure_list(s, caller, query)

    def exposure_list(self, s, caller, query):
        q = parse_qs(query, keep_blank_values=True, strict_parsing=False)
        if any(k not in {"deployment_id", "limit", "after"} or len(v) != 1 for k, v in q.items()): err_validation()
        did = q.get("deployment_id", [None])[0]
        limit_s = q.get("limit", ["100"])[0]
        if not limit_s.isascii() or not limit_s.isdigit(): err_validation()
        limit = integer(int(limit_s), 1, 500)
        after = q.get("after", [None])[0]
        if did is not None:
            named(did, ID_RE)
            dep = s["deployments"].get(did)
            if dep is None or (caller.startswith("team:") and dep["team_id"] != caller[5:]): fail(404, "not_found", "The requested resource was not found.")
        if after is not None:
            parts = after.split("/")
            if len(parts) != 2: err_validation()
            named(parts[0], ID_RE); named(parts[1], ID_RE)
        rows = [e for e in s["exposures"] if e["closed_day"] is None and (not caller.startswith("team:") or s["deployments"][e["deployment_id"]]["team_id"] == caller[5:]) and (did is None or e["deployment_id"] == did)]
        rows.sort(key=lambda e: (e["deployment_id"], e["advisory_id"]))
        if after is not None: rows = [e for e in rows if (e["deployment_id"], e["advisory_id"]) > tuple(after.split("/"))]
        page = rows[:limit]
        self.respond(200, {"exposures": [exposure_view(s, e) for e in page], "has_more": len(rows) > limit})

    def mutate(self, route, caller, ids, b, s):
        if route == "release":
            b = obj(b, {"package", "version", "day"}, {"package", "version", "day"})
            p = named(b["package"], NAME_RE); v = string(b["version"]); version(v); d = integer(b["day"], 0)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            if any(x["package"] == p and x["version"] == v for x in s["releases"]): fail(409, "already_released", "This package version has already been released.")
            item = {"package": p, "version": v, "day": d}; s["releases"].append(item)
            return 201, {"release": item}
        if route == "advisory":
            b = obj(b, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"}, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
            aid = named(b["advisory_id"], ID_RE); p = named(b["package"], NAME_RE); d = integer(b["day"], 0)
            if not isinstance(b["ranges"], list) or not 1 <= len(b["ranges"]) <= 10: err_validation()
            ranges = []
            for r in b["ranges"]:
                r = obj(r, {"introduced", "fixed"}, {"introduced", "fixed"})
                lo = r["introduced"]; hi = r["fixed"]
                if lo is not None: version(lo)
                if hi is not None: version(hi)
                if lo is not None and hi is not None and version(lo) >= version(hi): err_validation()
                ranges.append({"introduced": lo, "fixed": hi})
            sev = integer(b["severity"], 0, 100); lik = integer(b["likelihood"], 0, 1000)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            if aid in s["advisories"] or aid in s["teams"] or aid in s["deployments"]:
                fail(409, "already_exists", "This advisory already exists.")
            a = {"advisory_id": aid, "package": p, "ranges": ranges, "severity": sev, "likelihood": lik, "published_day": d, "exploited_day": None}
            s["advisories"][aid] = a
            for did in sorted(s["deployments"]): reconcile(s, did, d)
            return 201, {"advisory": a}
        if route == "exploit":
            b = obj(b, {"day"}, {"day"}); d = integer(b["day"], 0)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            a = s["advisories"][ids["advisory_id"]]
            if a["exploited_day"] is not None: fail(409, "already_exploited", "This advisory has already been flagged exploited.")
            a["exploited_day"] = d
            return 200, {"advisory": a}
        if route == "scan":
            b = obj(b, {"day", "packages"}, {"day", "packages"}); d = integer(b["day"], 0)
            if not isinstance(b["packages"], list): err_validation()
            pkgs = {}
            for x in b["packages"]:
                x = obj(x, {"package", "version"}, {"package", "version"})
                p = named(x["package"], NAME_RE); v = string(x["version"]); version(v)
                if p in pkgs: err_validation()
                pkgs[p] = v
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            if any(not any(r["package"] == p and r["version"] == v for r in s["releases"]) for p, v in pkgs.items()):
                fail(409, "unknown_release", "A package version has not been released.")
            dep = s["deployments"][ids["deployment_id"]]; dep["packages"] = pkgs; dep["last_scan_day"] = d
            reconcile(s, ids["deployment_id"], d)
            return 200, {"deployment": deployment_view(dep)}
        if route == "change":
            b = obj(b, {"day", "criticality", "windows"}, {"day"})
            d = integer(b["day"], 0)
            if "criticality" not in b and "windows" not in b: err_validation()
            c = integer(b["criticality"], 1, 5) if "criticality" in b else None
            w = windows_valid(b["windows"]) if "windows" in b else None
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            dep = s["deployments"][ids["deployment_id"]]
            if c is not None: dep["criticality"] = c
            if w is not None: dep["windows"] = w
            dep["history"].append({"day": d, "criticality": dep["criticality"], "windows": dep["windows"]})
            return 200, {"deployment": deployment_view(dep)}
        if route == "tokens":
            b = obj(b, {"team_id", "role", "feed", "scanner", "token", "day"}, {"token", "day"})
            d = integer(b["day"], 0); tok = string(b["token"])
            selectors = [k for k in ("team_id", "role", "feed", "scanner") if k in b]
            if len(selectors) != 1: err_validation()
            sel = selectors[0]
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            if sel == "team_id":
                tid = named(b[sel], ID_RE)
                if tid not in s["teams"]: fail(404, "not_found", "The requested resource was not found.")
                target = "team:" + tid
            elif sel in ("feed", "scanner"):
                if b[sel] is not True: err_validation()
                target = sel
            else:
                role = b["role"]
                if role not in ("feed", "scanner") or not isinstance(role, str): err_validation()
                target = role
            if tok in s["used_tokens"]: fail(409, "token_taken", "This token has already been used.")
            s["used_tokens"].append(tok)
            if target.startswith("team:"): s["teams"][target[5:]]["token"] = tok
            else: s["role_tokens"][target] = tok
            return 200, {"token": {"team_id": target[5:] if target.startswith("team:") else target, "day": d}}
        if route == "plan":
            b = obj(b, {"day", "slots"}, {"day", "slots"}); d = integer(b["day"], 0); slots = integer(b["slots"], 0, 1000)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            if str(d) in s["plans"]: fail(409, "already_planned", "A plan already exists for this day.")
            candidates = []
            for e in s["exposures"]:
                if e["closed_day"] is not None: continue
                did, aid = e["deployment_id"], e["advisory_id"]
                dep, a = s["deployments"][did], s["advisories"][aid]
                hist = [h for h in dep["history"] if h["day"] <= d]
                meta = hist[-1] if hist else dep["history"][0]
                if d % 7 not in meta["windows"]: continue
                current = dep["packages"].get(a["package"])
                if current is None: continue
                options = sorted((version(x["version"]), x["version"]) for x in s["releases"] if x["package"] == a["package"] and x["day"] <= d and version(x["version"]) > version(current))
                fix = next((v for _, v in options if not inside(v, a["ranges"])), None)
                if fix is None: continue
                exploited = a["exploited_day"] is not None and a["exploited_day"] <= d
                weight = meta["criticality"] * a["severity"] * (10 if exploited else 1) * (5 if d > e["fix_by"] else 1)
                candidates.append((-weight, did, aid, a["package"], fix))
            candidates.sort()
            upgrades, occupied = [], set()
            for _, did, aid, p, v in candidates:
                if len(upgrades) >= slots: break
                pair = (did, p)
                if pair in occupied: continue
                upgrades.append({"deployment_id": did, "package": p, "version": v}); occupied.add(pair)
            result = {"day": d, "slots": slots, "upgrades": upgrades}; s["plans"][str(d)] = result
            return 201, {"plan": result}
        fail(404, "not_found", "The requested resource was not found.")


def validate_export_state(st):
    try:
        if not isinstance(st, dict) or set(st) != set(fresh_state()) or st.get("format") != 1: err_validation()
        integer(st.get("day"), 0)
        for name, typ in (("teams", dict), ("deployments", dict), ("role_tokens", dict),
                          ("releases", list), ("advisories", dict), ("exposures", list),
                          ("plans", dict), ("idempotency", dict), ("used_tokens", list)):
            if not isinstance(st[name], typ): err_validation()
        if set(st["role_tokens"]) != {"feed", "scanner", "ops"}: err_validation()
        ids, tokens = set(), st["used_tokens"]
        if len(tokens) != len(set(tokens)) or any(not isinstance(t, str) or not t for t in tokens): err_validation()
        current_tokens = list(st["role_tokens"].values())
        if any(not isinstance(t, str) or not t for t in current_tokens): err_validation()
        for tid, rec in st["teams"].items():
            named(tid, ID_RE)
            if tid in ids or not isinstance(rec, dict) or set(rec) != {"token"}: err_validation()
            ids.add(tid); current_tokens.append(string(rec["token"]))
        if len(current_tokens) != len(set(current_tokens)) or any(t not in tokens for t in current_tokens): err_validation()
        for did, dep in st["deployments"].items():
            named(did, ID_RE)
            if did in ids or not isinstance(dep, dict) or set(dep) != {"deployment_id", "team_id", "criticality", "windows", "packages", "last_scan_day", "history"}: err_validation()
            ids.add(did)
            if dep["deployment_id"] != did or dep["team_id"] not in st["teams"]: err_validation()
            integer(dep["criticality"], 1, 5); windows_valid(dep["windows"])
            if not isinstance(dep["packages"], dict) or not isinstance(dep["history"], list) or not dep["history"]: err_validation()
            if dep["last_scan_day"] is not None: integer(dep["last_scan_day"], 0, st["day"])
            for p, v in dep["packages"].items(): named(p, NAME_RE); version(v)
            previous_history_day = -1
            for hist in dep["history"]:
                if set(hist) != {"day", "criticality", "windows"}: err_validation()
                history_day = integer(hist["day"], 0, st["day"])
                integer(hist["criticality"], 1, 5); windows_valid(hist["windows"])
                if history_day < previous_history_day: err_validation()
                previous_history_day = history_day
            if dep["history"][0]["day"] != 0: err_validation()
            latest = dep["history"][-1]
            if latest["criticality"] != dep["criticality"] or latest["windows"] != dep["windows"]: err_validation()
        releases = set()
        release_days = {}
        for r in st["releases"]:
            if not isinstance(r, dict) or set(r) != {"package", "version", "day"}: err_validation()
            named(r["package"], NAME_RE); version(r["version"]); integer(r["day"], 0, st["day"])
            k = (r["package"], r["version"])
            if k in releases: err_validation()
            releases.add(k)
            release_days[k] = r["day"]
        for aid, a in st["advisories"].items():
            named(aid, ID_RE)
            if aid in ids or not isinstance(a, dict) or set(a) != {"advisory_id", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"}: err_validation()
            ids.add(aid)
            if a["advisory_id"] != aid: err_validation()
            named(a["package"], NAME_RE); integer(a["severity"], 0, 100); integer(a["likelihood"], 0, 1000); integer(a["published_day"], 0, st["day"])
            if a["exploited_day"] is not None: integer(a["exploited_day"], a["published_day"], st["day"])
            if not isinstance(a["ranges"], list) or not 1 <= len(a["ranges"]) <= 10: err_validation()
            for rg in a["ranges"]:
                if set(rg) != {"introduced", "fixed"}: err_validation()
                lo, hi = rg["introduced"], rg["fixed"]
                if lo is not None: version(lo)
                if hi is not None: version(hi)
                if lo is not None and hi is not None and version(lo) >= version(hi): err_validation()
        exposure_history, active_pairs = {}, set()
        for e in st["exposures"]:
            if not isinstance(e, dict) or set(e) != {"deployment_id", "advisory_id", "package", "version", "opened_day", "fix_by", "closed_day"}: err_validation()
            did, aid = e["deployment_id"], e["advisory_id"]
            if did not in st["deployments"] or aid not in st["advisories"]: err_validation()
            dep, advisory = st["deployments"][did], st["advisories"][aid]
            named(e["package"], NAME_RE); version(e["version"])
            opened = integer(e["opened_day"], 0, st["day"])
            fix_by = integer(e["fix_by"], opened)
            if e["package"] != advisory["package"] or not inside(e["version"], advisory["ranges"]): err_validation()
            if opened < advisory["published_day"] or fix_by != opened + severity_days(advisory["severity"]): err_validation()
            if release_days.get((e["package"], e["version"]), st["day"] + 1) > opened: err_validation()
            if e["closed_day"] is not None: integer(e["closed_day"], opened, st["day"])
            pair = (did, aid)
            prior = exposure_history.get(pair)
            if prior is not None and (prior["closed_day"] is None or prior["closed_day"] > opened): err_validation()
            exposure_history[pair] = e
            if e["closed_day"] is None:
                if pair in active_pairs or dep["packages"].get(advisory["package"]) != e["version"]: err_validation()
                active_pairs.add(pair)
        expected_active = set()
        for did, dep in st["deployments"].items():
            for aid, advisory in st["advisories"].items():
                current = dep["packages"].get(advisory["package"])
                if current is not None and inside(current, advisory["ranges"]):
                    expected_active.add((did, aid))
        if active_pairs != expected_active: err_validation()
        for d, p in st["plans"].items():
            integer(int(d), 0, st["day"])
            if not isinstance(p, dict) or set(p) != {"day", "slots", "upgrades"} or p["day"] != int(d): err_validation()
            integer(p["slots"], 0, 1000)
            if not isinstance(p["upgrades"], list) or len(p["upgrades"]) > p["slots"]: err_validation()
        sequence_limit = integer(st["sequence"], 0)
        records = list(st["idempotency"].items())
        for _, rec in records:
            if not isinstance(rec, dict): err_validation()
            integer(rec.get("sequence"), 1, sequence_limit)
        records.sort(key=lambda item: item[1]["sequence"])
        release_sequences = {}
        for _, rec in records:
            response = rec.get("body")
            if rec.get("status") == 201 and isinstance(response, dict) and set(response) == {"release"}:
                release = response["release"]
                if isinstance(release, dict) and set(release) == {"package", "version", "day"}:
                    release_sequences.setdefault((release["package"], release["version"]), []).append(rec["sequence"])
        expected_sequence = 1
        accepted_day = 0
        for idem_key, rec in records:
            if not isinstance(idem_key, str) or "\0" not in idem_key: err_validation()
            caller, _, request_key = idem_key.partition("\0")
            if not request_key or (caller not in ("feed", "scanner", "ops") and not caller.startswith("team:")): err_validation()
            if caller.startswith("team:") and caller[5:] not in st["teams"]: err_validation()
            if set(rec) != {"hash", "status", "body", "request", "sequence"} or not isinstance(rec["hash"], str) or not re.fullmatch(r"[0-9a-f]{64}", rec["hash"]): err_validation()
            if rec["sequence"] != expected_sequence: err_validation()
            current_sequence = expected_sequence
            expected_sequence += 1
            status = integer(rec["status"], 100, 599)
            response = rec["body"]
            if not isinstance(response, dict): err_validation()
            request = rec["request"]
            if not isinstance(request, dict) or set(request) != {"method", "path", "body"} or request["method"] != "POST" or not isinstance(request["path"], str) or not isinstance(request["body"], dict): err_validation()
            route, path_ids, allowed, mutating = Handler.route(None, request["path"], request["method"])
            role = caller.split(":", 1)[0]
            if route is None or not mutating or role not in allowed or rec["hash"] != idempotency_hash(request["method"], request["path"], request["body"]): err_validation()
            Handler.validate_body(None, route, request["body"])
            if status >= 400:
                if set(response) != {"error"} or not isinstance(response["error"], dict) or set(response["error"]) != {"code", "message"} or not isinstance(response["error"]["code"], str) or not isinstance(response["error"]["message"], str): err_validation()
                error = response["error"]
                if error["code"] == "stale_time":
                    day = request["body"].get("day")
                    if status != 409 or error["message"] != "The request day is earlier than the highest accepted day." or not isinstance(day, int) or isinstance(day, bool) or day >= accepted_day: err_validation()
                    continue
                if route == "scan" and error["code"] == "unknown_release":
                    if status != 409 or error["message"] != "A package version has not been released.": err_validation()
                    day = request["body"]["day"]
                    if day < accepted_day: err_validation()
                    was_missing = any(
                        not any(r["package"] == x["package"] and r["version"] == x["version"] for r in st["releases"])
                        or any(seq > current_sequence for seq in release_sequences.get((x["package"], x["version"]), []))
                        for x in request["body"]["packages"]
                    )
                    if was_missing: continue
                    err_validation()
                try:
                    Handler.mutate(None, route, caller, path_ids, request["body"], st)
                except ApiError as e:
                    if (e.status, {"error": {"code": e.code, "message": e.message}}) == (status, response):
                        continue
                    err_validation()
                if route == "scan" and response["error"]["code"] == "unknown_release":
                    missing = any(not any(r["package"] == x["package"] and r["version"] == x["version"] for r in st["releases"]) for x in request["body"]["packages"])
                    if missing:
                        continue
                err_validation()
            if status == 201 and set(response) == {"release"}:
                release = response["release"]
                if not isinstance(release, dict) or set(release) != {"package", "version", "day"}: err_validation()
                named(release["package"], NAME_RE); version(release["version"]); integer(release["day"], 0, st["day"])
                if caller != "feed" or release not in st["releases"] or rec["hash"] != idempotency_hash("POST", "/releases", release): err_validation()
            elif status == 201 and set(response) == {"advisory"}:
                advisory = response["advisory"]
                if not isinstance(advisory, dict) or set(advisory) != {"advisory_id", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"}: err_validation()
                stored = st["advisories"].get(advisory["advisory_id"])
                if stored is None or advisory != dict(stored, exploited_day=None): err_validation()
                request_body = {k: advisory[k] for k in ("advisory_id", "package", "ranges", "severity", "likelihood")}
                request_body["day"] = advisory["published_day"]
                if caller != "feed" or rec["hash"] != idempotency_hash("POST", "/advisories", request_body): err_validation()
            elif status == 200 and set(response) == {"advisory"}:
                advisory = response["advisory"]
                if not isinstance(advisory, dict) or advisory.get("exploited_day") is None or st["advisories"].get(advisory.get("advisory_id")) != advisory: err_validation()
                exploit_body = {"day": advisory["exploited_day"]}
                exploit_path = "/advisories/" + advisory["advisory_id"] + "/exploited"
                if caller != "feed" or rec["hash"] != idempotency_hash("POST", exploit_path, exploit_body): err_validation()
            elif status == 201 and set(response) == {"plan"}:
                plan = response["plan"]
                if not isinstance(plan, dict) or st["plans"].get(str(plan.get("day"))) != plan: err_validation()
                plan_body = {"day": plan["day"], "slots": plan["slots"]}
                if caller != "ops" or rec["hash"] != idempotency_hash("POST", "/plans", plan_body): err_validation()
            elif status == 200 and set(response) == {"token"}:
                token = response["token"]
                if not isinstance(token, dict) or set(token) != {"team_id", "day"}: err_validation()
                if token["team_id"] not in st["teams"] and token["team_id"] not in ("feed", "scanner"): err_validation()
                integer(token["day"], 0, st["day"])
                token_path, token_bodies = "/tokens", []
                if token["team_id"] in st["teams"]:
                    token_bodies = [{"team_id": token["team_id"], "token": t, "day": token["day"]} for t in st["used_tokens"]]
                else:
                    role = token["team_id"]
                    token_bodies = [{role: True, "token": t, "day": token["day"]} for t in st["used_tokens"]]
                    token_bodies.extend({"role": role, "token": t, "day": token["day"]} for t in st["used_tokens"])
                if caller != "ops" or not any(rec["hash"] == idempotency_hash("POST", token_path, b) for b in token_bodies): err_validation()
            elif status == 200 and set(response) == {"deployment"}:
                view = response["deployment"]
                if not isinstance(view, dict) or set(view) != {"deployment_id", "team_id", "criticality", "windows", "packages", "last_scan_day"}: err_validation()
                dep = st["deployments"].get(view["deployment_id"])
                if dep is None or view["team_id"] != dep["team_id"]: err_validation()
                integer(view["criticality"], 1, 5)
                if not any(h["criticality"] == view["criticality"] and h["windows"] == view["windows"] for h in dep["history"]): err_validation()
                if windows_valid(view["windows"]) != view["windows"]: err_validation()
                if not isinstance(view["packages"], list): err_validation()
                prior_package = None
                for package in view["packages"]:
                    if not isinstance(package, dict) or set(package) != {"package", "version"}: err_validation()
                    named(package["package"], NAME_RE); version(package["version"])
                    if prior_package is not None and package["package"] <= prior_package: err_validation()
                    prior_package = package["package"]
                scan_day = view["last_scan_day"]
                if scan_day is None:
                    if view["packages"]: err_validation()
                else:
                    scan_day = integer(scan_day, 0, st["day"])
                    if any(release_days.get((x["package"], x["version"]), st["day"] + 1) > scan_day for x in view["packages"]): err_validation()
                    if dep["last_scan_day"] is None or scan_day > dep["last_scan_day"]: err_validation()
                path = "/deployments/" + view["deployment_id"]
                scan_body = None if scan_day is None else {"day": scan_day, "packages": view["packages"]}
                scan_hash = None
                change_hashes = set()
                if scan_body is not None:
                    scan_hash = idempotency_hash("POST", path + "/scans", scan_body)
                for hist in dep["history"]:
                    if hist["criticality"] == view["criticality"] and hist["windows"] == view["windows"]:
                        change_hashes.add(idempotency_hash("POST", path + "/changes", {"day": hist["day"], "criticality": view["criticality"], "windows": view["windows"]}))
                        change_hashes.add(idempotency_hash("POST", path + "/changes", {"day": hist["day"], "criticality": view["criticality"]}))
                        change_hashes.add(idempotency_hash("POST", path + "/changes", {"day": hist["day"], "windows": view["windows"]}))
                if (caller == "scanner" and rec["hash"] != scan_hash) or (caller == "ops" and rec["hash"] not in change_hashes) or caller not in ("scanner", "ops"): err_validation()
            else:
                err_validation()
            if status in (200, 201):
                body_day = request["body"].get("day")
                if isinstance(body_day, int) and not isinstance(body_day, bool):
                    accepted_day = max(accepted_day, body_day)
        if expected_sequence != sequence_limit + 1 or accepted_day != st["day"]:
            err_validation()
    except ApiError:
        raise
    except Exception:
        err_validation()


def main():
    global STORE
    STORE = Store()
    port = int(os.environ.get("PORT", "8080"))
    if port < 1 or port > 65535: raise SystemExit("PORT must be 1..65535")
    server = ExposureHTTPServer(("0.0.0.0", port), Handler)
    server.serve_forever()


if __name__ == "__main__":
    main()
