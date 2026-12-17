import hashlib
import json
import os
import re
import sqlite3
import threading
from copy import deepcopy
from functools import total_ordering
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import legacy_stage1
import legacy_stage3


DB_PATH = os.environ.get("EXPOSURE_DB", "/data/exposure.sqlite3")
VERSION_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})$")
WREN_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?$")
HERON_RE = re.compile(r"^(?:(0|[1-9][0-9]{0,8})!)?((?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){0,4})(?:(a|b|rc)(0|[1-9][0-9]{0,8})|\.(post|dev)(0|[1-9][0-9]{0,8}))?$")
CRANE_RE = re.compile(r"^(?:(0|[1-9][0-9]{0,8}):)?([0-9A-Za-z.+~]+?)(?:-([0-9A-Za-z.+~]+))?$")
ECOSYSTEMS = ("plain", "wren", "heron", "crane")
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


def ecosystem(value=None):
    value = "plain" if value is None else value
    if not isinstance(value, str) or value not in ECOSYSTEMS:
        err_validation()
    return value


def package_key(eco, name):
    return ecosystem(eco) + "\0" + name


@total_ordering
class VersionKey:
    def __init__(self, eco, parsed):
        self.eco, self.parsed = eco, parsed

    def __eq__(self, other):
        return isinstance(other, VersionKey) and self.eco == other.eco and compare_parsed(self.eco, self.parsed, other.parsed) == 0

    def __lt__(self, other):
        if not isinstance(other, VersionKey) or self.eco != other.eco:
            raise TypeError("versions from different ecosystems are not comparable")
        return compare_parsed(self.eco, self.parsed, other.parsed) < 0


def version(value, eco="plain"):
    eco = ecosystem(eco)
    if not isinstance(value, str) or len(value) > 64:
        err_validation()
    if eco == "plain":
        m = VERSION_RE.fullmatch(value)
        if not m: err_validation()
        parsed = tuple(map(int, m.groups()))
    elif eco == "wren":
        m = WREN_RE.fullmatch(value)
        if not m: err_validation()
        core = tuple(map(int, m.group(1, 2, 3)))
        pre = m.group(4)
        identifiers = []
        if pre is not None:
            for part in pre.split("."):
                if part.isdigit():
                    if len(part) > 9 or (len(part) > 1 and part[0] == "0"): err_validation()
                    identifiers.append((1, int(part)))
                else:
                    identifiers.append((0, part))
        parsed = (core, pre is not None, identifiers)
    elif eco == "heron":
        m = HERON_RE.fullmatch(value)
        if not m: err_validation()
        epoch = int(m.group(1) or 0)
        release = tuple(map(int, m.group(2).split(".")))
        suffix = m.group(3) or m.group(5)
        number = int(m.group(4) or m.group(6) or 0)
        rank = {"dev": 0, "a": 1, "b": 2, "rc": 3, None: 4, "post": 5}[suffix]
        parsed = (epoch, release, rank, number)
    else:
        m = CRANE_RE.fullmatch(value)
        if not m: err_validation()
        epoch = int(m.group(1) or 0)
        upstream, revision = m.group(2), m.group(3) or "0"
        if not upstream or not upstream[0].isdigit(): err_validation()
        if any(len(x) > 9 for part in (upstream, revision) for x in re.findall(r"[0-9]+", part)): err_validation()
        parsed = (epoch, upstream, revision)
    return VersionKey(eco, parsed)


def compare_runs(a, b):
    i = j = 0
    while i < len(a) or j < len(b):
        ai, bj = i, j
        while i < len(a) and not a[i].isdigit(): i += 1
        while j < len(b) and not b[j].isdigit(): j += 1
        ar, br = a[ai:i], b[bj:j]
        for k in range(max(len(ar), len(br))):
            ac = ar[k] if k < len(ar) else ""
            bc = br[k] if k < len(br) else ""
            def order(c):
                if c == "~": return -1
                if c == "": return 0
                if c.isalpha(): return ord(c)
                return 300 if c == "." else 301
            if order(ac) != order(bc): return -1 if order(ac) < order(bc) else 1
        ai, bj = i, j
        while i < len(a) and a[i].isdigit(): i += 1
        while j < len(b) and b[j].isdigit(): j += 1
        an, bn = int(a[ai:i] or 0), int(b[bj:j] or 0)
        if an != bn: return -1 if an < bn else 1
    return 0


def compare_parsed(eco, a, b):
    if eco == "plain": return (a > b) - (a < b)
    if eco == "wren":
        if a[0] != b[0]: return (a[0] > b[0]) - (a[0] < b[0])
        if a[1] != b[1]: return 1 if not a[1] else -1
        if not a[1]: return 0
        for x, y in zip(a[2], b[2]):
            if x[0] != y[0]: return 1 if x[0] > y[0] else -1
            c = (x[1] > y[1]) - (x[1] < y[1])
            if c: return c
        return (len(a[2]) > len(b[2])) - (len(a[2]) < len(b[2]))
    if eco == "heron":
        if a[0] != b[0]: return (a[0] > b[0]) - (a[0] < b[0])
        for x, y in zip(a[1] + (0,) * (5-len(a[1])), b[1] + (0,) * (5-len(b[1]))):
            if x != y: return (x > y) - (x < y)
        return (a[2:] > b[2:]) - (a[2:] < b[2:])
    if a[0] != b[0]: return (a[0] > b[0]) - (a[0] < b[0])
    c = compare_runs(a[1], b[1])
    return c if c else compare_runs(a[2], b[2])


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
    return {"format": 4, "day": 0, "as_of_floor": 0, "import_floor_sequence": 0,
            "teams": {}, "deployments": {}, "role_tokens": {},
            "used_tokens": [], "releases": [], "advisories": {}, "exposures": [],
            "plans": {}, "idempotency": {}, "sequence": 0, "yanks": [], "freezes": [],
            "advisory_history": {}, "acceptances": []}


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


def inside(v, ranges, eco="plain"):
    for r in ranges:
        lo = version(r["introduced"], eco) if r["introduced"] is not None else None
        hi = version(r["fixed"], eco) if r["fixed"] is not None else None
        vv = version(v, eco)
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
        eco = advisory.get("ecosystem", "plain")
        key = package_key(eco, advisory["package"])
        current = dep["packages"].get(key)
        is_open = (current is not None and day >= advisory["published_day"]
                   and (advisory.get("withdrawn_day") is None or day < advisory["withdrawn_day"])
                   and inside(current, advisory["ranges"], eco))
        existing = active_exposure(state, did, aid)
        if existing and not is_open:
            existing["closed_day"] = day
        elif existing and is_open:
            existing["version"] = current
        elif is_open:
            state["exposures"].append({"deployment_id": did, "advisory_id": aid,
                "ecosystem": eco, "package": advisory["package"], "version": current, "opened_day": day,
                "fix_by": day + severity_days(advisory["severity"]), "closed_day": None})


def temporal_snapshot(source, as_of, known=None):
    """Project the event log at an exposure day and, optionally, a knowledge cutoff."""
    records = sorted(source["idempotency"].items(), key=lambda item: item[1]["sequence"])
    if known is not None:
        cutoff = next((i for i, (_, rec) in enumerate(records)
                       if rec["status"] in (200, 201)
                       and isinstance(rec.get("request", {}).get("body"), dict)
                       and isinstance(rec["request"]["body"].get("day"), int)
                       and not isinstance(rec["request"]["body"].get("day"), bool)
                       and rec["request"]["body"]["day"] > known), len(records))
        records = records[:cutoff]

    view = fresh_state()
    view["teams"] = deepcopy(source["teams"])
    view["role_tokens"] = deepcopy(source["role_tokens"])
    view["used_tokens"] = deepcopy(source["used_tokens"])
    view["as_of_floor"] = source.get("as_of_floor", 0)
    view["day"] = as_of
    for did, dep in source["deployments"].items():
        initial = deepcopy(dep["history"][0])
        view["deployments"][did] = {"deployment_id": did, "team_id": dep["team_id"],
            "criticality": initial["criticality"], "windows": initial["windows"], "packages": {},
            "last_scan_day": None, "history": [initial], "scan_history": []}

    events = []
    for _, rec in records:
        if rec["status"] not in (200, 201):
            continue
        req = rec["request"]; body = req["body"]
        route, ids, _, _ = Handler.route(None, req["path"], "POST")
        if route is None: continue
        day = body.get("day")
        seq = rec["sequence"]
        if route == "release" and day <= as_of:
            item = rec["body"].get("release")
            if item: events.append((day, seq, "release", deepcopy(item)))
        elif route == "advisory" and day <= as_of:
            item = rec["body"].get("advisory")
            if item: events.append((day, seq, "publish", deepcopy(item)))
        elif route == "exploit":
            item = rec["body"].get("advisory")
            effective = body.get("since", day)
            if item and effective <= as_of: events.append((effective, seq, "exploit", {"advisory_id": ids["advisory_id"], "day": effective}))
        elif route == "amendment" and day <= as_of:
            item = rec["body"].get("advisory")
            if item: events.append((day, seq, "amendment", {"advisory": deepcopy(item), "request": deepcopy(body), "advisory_id": ids["advisory_id"]}))
        elif route == "withdrawal" and day <= as_of:
            events.append((day, seq, "withdrawal", {"advisory_id": ids["advisory_id"]}))
        elif route == "scan" and day <= as_of:
            events.append((day, seq, "scan", {"deployment_id": ids["deployment_id"], "packages": deepcopy(body["packages"])}))
        elif route == "change" and day <= as_of:
            events.append((day, seq, "change", {"deployment_id": ids["deployment_id"], "body": deepcopy(body)}))
        elif route == "acceptance" and day <= as_of:
            item = rec["body"].get("acceptance")
            if item: events.append((day, seq, "acceptance", deepcopy(item)))
        elif route == "yank" and day <= as_of:
            item = rec["body"].get("yank")
            if item: events.append((day, seq, "yank", deepcopy(item)))
        elif route == "freeze" and day <= as_of:
            item = rec["body"].get("freeze")
            if item: events.append((day, seq, "freeze", deepcopy(item)))

    for day, seq, kind, payload in sorted(events, key=lambda event: (event[0], event[1])):
        if kind == "release":
            view["releases"].append(payload)
        elif kind == "publish":
            aid = payload["advisory_id"]
            payload.setdefault("amended_day", None); payload.setdefault("withdrawn_day", None)
            view["advisories"][aid] = payload
            for did in sorted(view["deployments"]): reconcile(view, did, day)
        elif kind == "exploit":
            advisory = view["advisories"].get(payload["advisory_id"])
            if advisory is not None and advisory["exploited_day"] is None: advisory["exploited_day"] = day
        elif kind == "amendment":
            aid = payload["advisory_id"]; advisory = view["advisories"].get(aid)
            if advisory is not None:
                req = payload["request"]
                if "ranges" in req: advisory["ranges"] = deepcopy(req["ranges"])
                if "severity" in req: advisory["severity"] = req["severity"]
                advisory["amended_day"] = day
                for did in sorted(view["deployments"]): reconcile(view, did, day)
        elif kind == "withdrawal":
            advisory = view["advisories"].get(payload["advisory_id"])
            if advisory is not None:
                advisory["withdrawn_day"] = day
                for did in sorted(view["deployments"]): reconcile(view, did, day)
        elif kind == "scan":
            dep = view["deployments"][payload["deployment_id"]]
            packages = {package_key(ecosystem(x.get("ecosystem")), x["package"]): x["version"] for x in payload["packages"]}
            dep["scan_history"].append({"day": day, "packages": deepcopy(packages), "sequence": seq})
            dep["packages"], dep["last_scan_day"] = deepcopy(packages), day
            reconcile(view, payload["deployment_id"], day)
        elif kind == "change":
            dep = view["deployments"][payload["deployment_id"]]; body = payload["body"]
            if "criticality" in body: dep["criticality"] = body["criticality"]
            if "windows" in body: dep["windows"] = windows_valid(body["windows"])
            dep["history"].append({"day": day, "criticality": dep["criticality"], "windows": dep["windows"]})
        elif kind == "acceptance":
            view["acceptances"].append(payload)
        elif kind == "yank":
            view["yanks"].append(payload)
        elif kind == "freeze":
            view["freezes"].append(payload)

    view["sequence"] = source["sequence"]
    return view


def release_for(state, eco, package, value):
    return next((r for r in state["releases"] if r.get("ecosystem", "plain") == eco
                 and r["package"] == package and version(r["version"], eco) == version(value, eco)), None)


def requirements_for(state, eco, package, value):
    release = release_for(state, eco, package, value)
    return release.get("requires", []) if release else []


def exposure_via(state, exposure, packages=None):
    dep = state["deployments"][exposure["deployment_id"]]
    eco = exposure.get("ecosystem", "plain")
    packages = dep["packages"] if packages is None else packages
    running = {key.split("\0", 1)[1]: value for key, value in packages.items()
               if key.split("\0", 1)[0] == eco}
    incoming = {name: 0 for name in running}
    graph = {name: [] for name in running}
    for name, value in running.items():
        for requirement in requirements_for(state, eco, name, value):
            target = requirement["package"]
            if target in running:
                graph[name].append(target)
                incoming[target] += 1
    tops = sorted(name for name, count in incoming.items() if count == 0)
    reached = []
    target = exposure["package"]
    for top in tops:
        pending, seen = [top], set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            pending.extend(graph.get(current, ()))
        if target in seen:
            reached.append(top)
    return reached


def exposure_view(state, e):
    a = state["advisories"][e["advisory_id"]]
    accepted_until = max((x["until"] for x in state.get("acceptances", [])
                          if x["deployment_id"] == e["deployment_id"] and x["advisory_id"] == e["advisory_id"]
                          and x["from"] <= state["day"] <= x["until"]), default=None)
    severity = a.get("severity", 0)
    fix_by = e["opened_day"] + severity_days(severity)
    exploited = a["exploited_day"] is not None and a["exploited_day"] <= state["day"]
    overdue = accepted_until is None and state["day"] > fix_by
    return {"deployment_id": e["deployment_id"], "advisory_id": e["advisory_id"],
            "ecosystem": e.get("ecosystem", "plain"),
            "package": e["package"], "version": e["version"], "via": exposure_via(state, e), "opened_day": e["opened_day"],
            "fix_by": fix_by, "exploited": exploited, "overdue": overdue, "accepted_until": accepted_until}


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
            "history": [{"day": 0, "criticality": c, "windows": w}], "scan_history": []}
    return st


def deployment_view(dep):
    return {"deployment_id": dep["deployment_id"], "team_id": dep["team_id"],
            "criticality": dep["criticality"], "windows": dep["windows"],
            "packages": [{"ecosystem": key.split("\0", 1)[0], "package": key.split("\0", 1)[1], "version": v}
                         for key, v in sorted(dep["packages"].items(), key=lambda kv: tuple(kv[0].split("\0", 1)))],
            "last_scan_day": dep["last_scan_day"]}


def require_keys_header(h):
    key = h.get("Idempotency-Key")
    if key is None or not KEY_RE.fullmatch(key):
        err_validation()
    return key


def release_available(state, eco, package, value, day, current=None):
    release = release_for(state, eco, package, value)
    if release is None or release["day"] > day:
        return False
    if current is not None and version(value, eco) <= version(current, eco):
        return False
    return not any(y.get("ecosystem", "plain") == eco and y["package"] == package
                   and y["day"] <= day and version(y["version"], eco) == version(value, eco)
                   for y in state["yanks"])


def plan_slot(upgrade):
    if upgrade["ecosystem"] == "plain":
        return ("plain", upgrade["deployment_id"], upgrade["package"], upgrade["version"])
    return (upgrade["ecosystem"], upgrade["package"], upgrade["version"])


def joint_requirements_hold(state, packages, changed):
    for source_key, source_version in packages.items():
        eco, source_package = source_key.split("\0", 1)
        for requirement in requirements_for(state, eco, source_package, source_version):
            target_key = package_key(eco, requirement["package"])
            if source_key not in changed and target_key not in changed:
                continue
            target_version = packages.get(target_key)
            if target_version is None or not inside(target_version, [requirement["range"]], eco):
                return False
    return True


def dependency_fix_sets(state, deployment_id, target_package, target_version, day, existing_upgrades):
    dep = state["deployments"][deployment_id]
    existing_for_dep = {package_key(u["ecosystem"], u["package"]): u["version"]
                        for u in existing_upgrades if u["deployment_id"] == deployment_id}
    base = dict(dep["packages"])
    base.update(existing_for_dep)
    target_key = next((k for k in base if k.split("\0", 1)[1] == target_package), None)
    if target_key is None:
        return []
    eco = target_key.split("\0", 1)[0]
    if target_key in existing_for_dep:
        return []
    if not release_available(state, eco, target_package, target_version, day, base[target_key]):
        return []
    fixed = {target_key: target_version}
    changed_already = set(existing_for_dep) | {target_key}
    rel = release_for(state, eco, target_package, target_version)
    if rel is None:
        return []

    def options_for(key, packages):
        pkg_eco, pkg = key.split("\0", 1)
        current = packages.get(key, base.get(key))
        if current is None or key in changed_already:
            return []
        options = [r["version"] for r in state["releases"]
                   if r.get("ecosystem", "plain") == pkg_eco and r["package"] == pkg
                   and release_available(state, pkg_eco, pkg, r["version"], day, current)]
        return sorted(set(options), key=lambda value: version(value, pkg_eco))

    solutions = []
    visited = set()

    def search(changes):
        signature = tuple(sorted(changes.items()))
        if signature in visited:
            return
        visited.add(signature)
        packages = dict(base)
        packages.update(changes)
        changed = changed_already | set(changes)
        if joint_requirements_hold(state, packages, changed):
            rows = []
            for key, value in changes.items():
                pkg_eco, pkg = key.split("\0", 1)
                rows.append({"deployment_id": deployment_id, "ecosystem": pkg_eco,
                             "package": pkg, "version": value})
            solutions.append(rows)
            return
        violations = []
        for source_key, source_version in packages.items():
            pkg_eco, source = source_key.split("\0", 1)
            for requirement in requirements_for(state, pkg_eco, source, source_version):
                target_key = package_key(pkg_eco, requirement["package"])
                if source_key not in changed and target_key not in changed:
                    continue
                got = packages.get(target_key)
                if got is None or not inside(got, [requirement["range"]], pkg_eco):
                    violations.append((source_key, target_key))
        if not violations:
            return
        source_key, target_key = violations[0]
        for key in (source_key, target_key):
            if key in changed or key not in packages:
                continue
            for value in options_for(key, packages):
                next_changes = dict(changes)
                next_changes[key] = value
                search(next_changes)

    search(fixed)
    # Keep only minimal sets for each target release; supersets never improve a plan.
    unique = {}
    for rows in solutions:
        signature = tuple(sorted((u["ecosystem"], u["package"], u["version"]) for u in rows))
        unique[signature] = rows
    results = list(unique.values())
    results.sort(key=lambda rows: (len(rows), tuple((u["ecosystem"], u["package"], version(u["version"], u["ecosystem"])) for u in sorted(rows, key=lambda x: (x["ecosystem"], x["package"])))))
    return results


def deployment_can_plan(state, deployment_id, day):
    dep = state["deployments"][deployment_id]
    history = [h for h in dep["history"] if h["day"] <= day]
    meta = history[-1] if history else dep["history"][0]
    if day % 7 not in meta["windows"]:
        return False
    return not any(f["deployment_id"] == deployment_id and f["from"] <= day <= f["until"] for f in state["freezes"])


def plan_candidates(state, day, upgrades):
    candidates = []
    for exposure in state["exposures"]:
        if exposure["closed_day"] is not None or exposure["opened_day"] > day:
            continue
        did, aid = exposure["deployment_id"], exposure["advisory_id"]
        if any(a["deployment_id"] == did and a["advisory_id"] == aid and a["from"] <= day <= a["until"]
               for a in state.get("acceptances", [])):
            continue
        dep, advisory = state["deployments"][did], state["advisories"][aid]
        if not deployment_can_plan(state, did, day):
            continue
        eco, package = advisory.get("ecosystem", "plain"), advisory["package"]
        package_key_value = package_key(eco, package)
        current = dep["packages"].get(package_key_value)
        if current is None:
            continue
        current_after_plan = next((u["version"] for u in upgrades if u["deployment_id"] == did
                                   and u["ecosystem"] == eco and u["package"] == package), current)
        if not inside(current_after_plan, advisory["ranges"], eco):
            continue
        options = sorted((r["version"] for r in state["releases"]
                          if r.get("ecosystem", "plain") == eco and r["package"] == package
                          and release_available(state, eco, package, r["version"], day, current_after_plan)
                          and not inside(r["version"], advisory["ranges"], eco)),
                         key=lambda value: version(value, eco))
        if not options:
            continue
        meta = [h for h in dep["history"] if h["day"] <= day]
        meta = meta[-1] if meta else dep["history"][0]
        exploited = advisory["exploited_day"] is not None and advisory["exploited_day"] <= day
        weight = meta["criticality"] * advisory["severity"] * (10 if exploited else 1) * (5 if day > exposure["fix_by"] else 1)
        candidates.append((-weight, did, aid, eco, package, options))
    candidates.sort()
    return candidates


def build_plan(state, day, slots):
    upgrades = []
    while True:
        candidates = plan_candidates(state, day, upgrades)
        one_upgrade_added = False
        for _, did, aid, eco, package, options in candidates:
            for target_version in options:
                sets = dependency_fix_sets(state, did, package, target_version, day, upgrades)
                one = next((rows for rows in sets if len(rows) == 1), None)
                if one is None or any((u["deployment_id"], u["ecosystem"], u["package"]) in
                                      {(x["deployment_id"], x["ecosystem"], x["package"]) for x in upgrades} for u in one):
                    continue
                proposed = upgrades + one
                occupied = {plan_slot(u) for u in proposed}
                if len(occupied) <= slots:
                    upgrades = proposed
                    one_upgrade_added = True
                    break
            if one_upgrade_added:
                break
        if one_upgrade_added:
            continue
        # Rule 4: if any jointly valid set closes an exposure, consume the fewest
        # available slots/upgrades for the first such exposure before stopping.
        selected = None
        for _, did, aid, eco, package, options in candidates:
            exposure_sets = []
            for target_version in options:
                exposure_sets.extend((target_version, rows) for rows in dependency_fix_sets(state, did, package, target_version, day, upgrades))
            exposure_sets.sort(key=lambda item: (len(item[1]), version(item[0], eco), tuple((u["ecosystem"], u["package"], u["version"]) for u in item[1])))
            for _, rows in exposure_sets:
                existing_pairs = {(x["deployment_id"], x["ecosystem"], x["package"]) for x in upgrades}
                if any((u["deployment_id"], u["ecosystem"], u["package"]) in existing_pairs for u in rows):
                    continue
                if len({plan_slot(u) for u in upgrades + rows}) <= slots:
                    selected = rows
                    break
            if selected is not None:
                break
        if selected is None:
            break
        upgrades.extend(selected)
    return {"day": day, "slots": slots, "upgrades": upgrades}


DASHBOARD_HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Exposure dashboard</title><style>
body{font:16px system-ui,sans-serif;margin:2rem auto;max-width:70rem;padding:0 1rem;color:#172033}label{display:block;margin:.8rem 0 .3rem}input,select,button{font:inherit;padding:.55rem}button{margin:.7rem .4rem .7rem 0}table{border-collapse:collapse;width:100%}td,th{text-align:left;padding:.5rem;border-bottom:1px solid #ccd3df}#dashboard-error{color:#a21d32}section{margin-top:1.5rem}
</style></head><body>
<h1>Exposure dashboard</h1><label for="ops-token">Operations token</label>
<input id="ops-token" data-testid="dashboard-token" type="text" autocomplete="off">
<button id="open" data-testid="dashboard-open">Open dashboard</button>
<button id="refresh" data-testid="dashboard-refresh">Refresh</button>
<p id="dashboard-error" data-testid="dashboard-error" role="alert" hidden></p>
<main id="dashboard-data" hidden>
<section aria-label="Fleet summary"><h2>Summary</h2><dl>
<dt>Day</dt><dd data-testid="summary-day"></dd><dt>Open exposures</dt><dd data-testid="summary-open-exposures"></dd>
<dt>Overdue</dt><dd data-testid="summary-overdue"></dd><dt>Exploited open</dt><dd data-testid="summary-exploited-open"></dd>
<dt>Risk</dt><dd data-testid="summary-risk"></dd></dl></section>
<section><h2>Open exposures</h2><label for="eco">Ecosystem</label>
<select id="eco" data-testid="exposures-ecosystem"><option value="">All ecosystems</option><option value="plain">plain</option><option value="wren">wren</option><option value="heron">heron</option><option value="crane">crane</option></select>
<table><thead><tr><th>Deployment</th><th>Advisory</th><th>Package</th><th>Version</th><th>Due</th><th>State</th></tr></thead><tbody data-testid="exposures"></tbody></table></section>
</main>
<script>
(()=>{
 const token=document.querySelector('[data-testid="dashboard-token"]'), error=document.querySelector('[data-testid="dashboard-error"]'), data=document.getElementById('dashboard-data'), eco=document.querySelector('[data-testid="exposures-ecosystem"]'), rows=document.querySelector('[data-testid="exposures"]');
 const summaryIds={day:'summary-day',open_exposures:'summary-open-exposures',overdue:'summary-overdue',exploited_open:'summary-exploited-open',risk:'summary-risk'};
 function clear(){for(const id of Object.values(summaryIds))document.querySelector('[data-testid="'+id+'"]').textContent='';rows.replaceChildren();data.hidden=true;}
 function fail(){clear();error.textContent='A valid operations token is required.';error.hidden=false;}
 async function get(path,t){const r=await fetch(path,{headers:{Authorization:'Bearer '+t}});let b={};try{b=await r.json()}catch{};if(!r.ok)throw Error(String(r.status));return b;}
 function showRows(list){rows.replaceChildren();for(const e of list){const tr=document.createElement('tr'), base='exposure-'+e.deployment_id+'/'+e.advisory_id;tr.dataset.testid=base;
   const cells=[['deployment',e.deployment_id],['advisory',e.advisory_id],['package',e.ecosystem+' '+e.package],['version',e.version],['due',String(e.fix_by)],['state',e.exploited?'exploited':e.overdue?'overdue':'open']];
   for(const [suffix,value] of cells){const td=document.createElement('td');td.dataset.testid=base+'-'+suffix;td.textContent=value;tr.appendChild(td)}rows.appendChild(tr)}}
 async function loadAll(){const t=token.value;if(!t){fail();return}error.hidden=true;clear();try{const [s,e]=await Promise.all([get('/summary',t),get('/exposures?limit=50'+(eco.value?'&ecosystem='+encodeURIComponent(eco.value):''),t)]);for(const [k,id] of Object.entries(summaryIds))document.querySelector('[data-testid="'+id+'"]').textContent=String(s[k]);showRows(e.exposures);data.hidden=false}catch{fail()}}
 async function loadRows(){if(data.hidden)return;const t=token.value;try{const e=await get('/exposures?limit=50'+(eco.value?'&ecosystem='+encodeURIComponent(eco.value):''),t);showRows(e.exposures)}catch{fail()}}
 document.querySelector('[data-testid="dashboard-open"]').addEventListener('click',loadAll);
 document.querySelector('[data-testid="dashboard-refresh"]').addEventListener('click',loadAll);
 eco.addEventListener('change',loadRows);
})();
</script></body></html>'''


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

    def respond_html(self, status, data):
        body = data.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.end_headers()
        self.wfile.write(body)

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
        if method == "GET" and path == "/dashboard":
            self.respond_html(200, DASHBOARD_HTML)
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
        body_eco = "plain"
        if route == "amendment":
            with STORE.transaction(False) as tx:
                body_eco = tx.state["advisories"][path_ids["advisory_id"]].get("ecosystem", "plain")
        self.validate_body(route, body, body_eco)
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

    def validate_body(self, route, b, body_eco="plain"):
        if route == "release":
            b = obj(b, {"ecosystem", "package", "version", "day", "requires"}, {"package", "version", "day"})
            eco = ecosystem(b.get("ecosystem")); package = named(b["package"], NAME_RE); version(b["version"], eco); integer(b["day"], 0)
            requirements = b.get("requires", [])
            if not isinstance(requirements, list) or len(requirements) > 10: err_validation()
            seen = set()
            for requirement in requirements:
                requirement = obj(requirement, {"package", "range"}, {"package", "range"})
                target = named(requirement["package"], NAME_RE)
                if target == package or target in seen: err_validation()
                seen.add(target)
                ranges = requirement["range"]
                ranges = obj(ranges, {"introduced", "fixed"}, {"introduced", "fixed"})
                lo, hi = ranges["introduced"], ranges["fixed"]
                if lo is not None: version(lo, eco)
                if hi is not None: version(hi, eco)
                if lo is not None and hi is not None and version(lo, eco) >= version(hi, eco): err_validation()
        elif route == "advisory":
            b = obj(b, {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "day"}, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
            eco = ecosystem(b.get("ecosystem")); named(b["advisory_id"], ID_RE); named(b["package"], NAME_RE); integer(b["day"], 0)
            if not isinstance(b["ranges"], list) or not 1 <= len(b["ranges"]) <= 10: err_validation()
            for r in b["ranges"]:
                r = obj(r, {"introduced", "fixed"}, {"introduced", "fixed"})
                lo, hi = r["introduced"], r["fixed"]
                if lo is not None: version(lo, eco)
                if hi is not None: version(hi, eco)
                if lo is not None and hi is not None and version(lo, eco) >= version(hi, eco): err_validation()
            integer(b["severity"], 0, 100); integer(b["likelihood"], 0, 1000)
        elif route == "exploit":
            b = obj(b, {"day", "since"}, {"day"}); integer(b["day"], 0)
            if "since" in b: integer(b["since"], 0, b["day"])
        elif route == "amendment":
            b = obj(b, {"day", "ranges", "severity"}, {"day"}); integer(b["day"], 0)
            if "ranges" not in b and "severity" not in b: err_validation()
            if "ranges" in b:
                if not isinstance(b["ranges"], list) or not 1 <= len(b["ranges"]) <= 10: err_validation()
                for r in b["ranges"]:
                    r = obj(r, {"introduced", "fixed"}, {"introduced", "fixed"})
                    eco = body_eco
                    lo, hi = r["introduced"], r["fixed"]
                    if lo is not None: version(lo, eco)
                    if hi is not None: version(hi, eco)
                    if lo is not None and hi is not None and version(lo, eco) >= version(hi, eco): err_validation()
            if "severity" in b: integer(b["severity"], 0, 100)
        elif route == "withdrawal":
            b = obj(b, {"day"}, {"day"}); integer(b["day"], 0)
        elif route == "acceptance":
            b = obj(b, {"deployment_id", "advisory_id", "until", "day"}, {"deployment_id", "advisory_id", "until", "day"})
            named(b["deployment_id"], ID_RE); named(b["advisory_id"], ID_RE)
            d = integer(b["day"], 0); integer(b["until"], d)
        elif route == "scan":
            b = obj(b, {"day", "packages"}, {"day", "packages"}); integer(b["day"], 0)
            if not isinstance(b["packages"], list): err_validation()
            seen = set()
            for x in b["packages"]:
                x = obj(x, {"ecosystem", "package", "version"}, {"package", "version"})
                eco = ecosystem(x.get("ecosystem")); p = named(x["package"], NAME_RE); version(x["version"], eco)
                key = package_key(eco, p)
                if key in seen: err_validation()
                seen.add(key)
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
        elif route == "yank":
            b = obj(b, {"ecosystem", "package", "version", "day"}, {"package", "version", "day"})
            eco = ecosystem(b.get("ecosystem")); named(b["package"], NAME_RE); version(b["version"], eco); integer(b["day"], 0)
        elif route == "freeze":
            b = obj(b, {"deployment_id", "from", "until", "day"}, {"deployment_id", "from", "until", "day"})
            named(b["deployment_id"], ID_RE); d = integer(b["day"], 0); start = integer(b["from"], 0); end = integer(b["until"], 0)
            if start < d or end < start: err_validation()

    def route(self, path, method):
        if method == "POST" and path == "/tokens": return "tokens", {}, ("ops",), True
        if method == "POST" and path == "/releases": return "release", {}, ("feed",), True
        if method == "POST" and path == "/advisories": return "advisory", {}, ("feed",), True
        if method == "POST" and path == "/acceptances": return "acceptance", {}, ("ops", "team"), True
        if method == "GET" and path == "/summary": return "get_summary", {}, ("ops",), False
        if method == "GET" and path == "/exposures": return "get_exposures", {}, ("ops", "team"), False
        if method == "POST" and path == "/plans": return "plan", {}, ("ops",), True
        if method == "POST" and path == "/yanks": return "yank", {}, ("feed",), True
        if method == "POST" and path == "/freezes": return "freeze", {}, ("ops", "team"), True
        m = re.fullmatch(r"/advisories/([^/]+)(?:/(exploited|amendments|withdrawal))?", path)
        if m:
            aid = m.group(1)
            if method == "GET" and not m.group(2): return "get_advisory", {"advisory_id": aid}, ("ops",), False
            if method == "POST" and m.group(2) == "exploited": return "exploit", {"advisory_id": aid}, ("feed",), True
            if method == "POST" and m.group(2) == "amendments": return "amendment", {"advisory_id": aid}, ("feed",), True
            if method == "POST" and m.group(2) == "withdrawal": return "withdrawal", {"advisory_id": aid}, ("feed",), True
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
            self.respond(200, {"format": "exposure-stage-4", "version": 1, "state": st,
                               "sha256": hashlib.sha256(json_bytes(st)).hexdigest()})
        elif method == "POST" and path == "/_test/import":
            body = self.read_body()
            b = obj(body, {"format", "version", "state", "sha256"}, {"format", "version", "state", "sha256"})
            if isinstance(b["version"], bool) or b["version"] != 1 or not isinstance(b["state"], dict): err_validation()
            if b["sha256"] != hashlib.sha256(json_bytes(b["state"])).hexdigest(): err_validation()
            if b["format"] == "exposure-stage-1":
                try:
                    legacy_stage1.validate_export_state(b["state"])
                except legacy_stage1.ApiError:
                    err_validation()
                imported = upgrade_stage2_state(legacy_stage3.convert_stage1_state(b["state"]))
            elif b["format"] == "exposure-stage-2":
                imported = upgrade_stage2_state(b["state"])
                validate_export_state(imported)
            elif b["format"] == "exposure-stage-3":
                imported = upgrade_stage3_state(b["state"])
            elif b["format"] == "exposure-stage-4":
                validate_export_state(b["state"])
                imported = b["state"]
            else:
                err_validation()
            with STORE.transaction(True) as tx: tx.state = imported
            self.respond(204)
        else:
            fail(404, "not_found", "The requested resource was not found.")

    def read_route(self, route, caller, ids, query):
        with STORE.transaction(False) as tx:
            s = tx.state
            if route == "get_deployment":
                q = parse_qs(query, keep_blank_values=True, strict_parsing=False)
                if any(k != "as_of" or len(values) != 1 for k, values in q.items()): err_validation()
                requested = None
                if "as_of" in q:
                    raw = q["as_of"][0]
                    if not raw.isascii() or not raw.isdigit(): err_validation()
                    requested = integer(int(raw), s["as_of_floor"], s["day"])
                if requested is not None:
                    records = sorted(s["idempotency"].items(), key=lambda item: item[1]["sequence"])
                    s = temporal_snapshot(s, requested)
                self.respond(200, {"deployment": deployment_view(s["deployments"][ids["deployment_id"]])})
            elif route == "get_advisory":
                self.respond(200, {"advisory": s["advisories"][ids["advisory_id"]]})
            elif route == "get_summary":
                q = parse_qs(query, keep_blank_values=True, strict_parsing=False)
                if any(k not in {"as_of", "known"} or len(values) != 1 for k, values in q.items()): err_validation()
                requested = None
                if "as_of" in q:
                    raw = q["as_of"][0]
                    if not raw.isascii() or not raw.isdigit(): err_validation()
                    requested = integer(int(raw), s["as_of_floor"], s["day"])
                if "known" in q:
                    if requested is None: err_validation()
                    raw_known = q["known"][0]
                    if not raw_known.isascii() or not raw_known.isdigit(): err_validation()
                    known = integer(int(raw_known), requested, s["day"])
                else: known = None
                requested = s["day"] if requested is None else requested
                s = temporal_snapshot(s, requested, known)
                open_es = [e for e in s["exposures"] if e["closed_day"] is None]
                views = [exposure_view(s, e) for e in open_es]
                overdue = sum(x["overdue"] for x in views)
                exploited = sum(x["exploited"] for x in views)
                risk = 0
                for e, exposure in zip(open_es, views):
                    d = s["deployments"][e["deployment_id"]]
                    crit = d["history"][0]["criticality"]
                    for h in d["history"]:
                        if h["day"] <= s["day"]: crit = h["criticality"]
                    accepted = exposure["accepted_until"] is not None
                    advisory = s["advisories"][e["advisory_id"]]
                    risk += 0 if accepted else crit * advisory["severity"] * (10 if exposure["exploited"] else 1) * (5 if exposure["overdue"] else 1)
                self.respond(200, {"day": s["day"], "open_exposures": len(open_es), "overdue": overdue, "exploited_open": exploited, "risk": risk})
            else:
                self.exposure_list(s, caller, query)

    def exposure_list(self, s, caller, query):
        q = parse_qs(query, keep_blank_values=True, strict_parsing=False)
        if any(k not in {"deployment_id", "limit", "after", "ecosystem", "as_of", "known"} or len(v) != 1 for k, v in q.items()): err_validation()
        did = q.get("deployment_id", [None])[0]
        limit_s = q.get("limit", ["100"])[0]
        if not limit_s.isascii() or not limit_s.isdigit(): err_validation()
        limit = integer(int(limit_s), 1, 500)
        after = q.get("after", [None])[0]
        eco = ecosystem(q["ecosystem"][0]) if "ecosystem" in q else None
        if did is not None:
            named(did, ID_RE)
            dep = s["deployments"].get(did)
            if dep is None or (caller.startswith("team:") and dep["team_id"] != caller[5:]): fail(404, "not_found", "The requested resource was not found.")
        if after is not None:
            parts = after.split("/")
            if len(parts) != 2: err_validation()
            named(parts[0], ID_RE); named(parts[1], ID_RE)
        requested = None
        if "as_of" in q:
            raw = q["as_of"][0]
            if not raw.isascii() or not raw.isdigit(): err_validation()
            requested = integer(int(raw), s["as_of_floor"], s["day"])
        if "known" in q:
            if requested is None: err_validation()
            raw_known = q["known"][0]
            if not raw_known.isascii() or not raw_known.isdigit(): err_validation()
            known = integer(int(raw_known), requested, s["day"])
        else: known = None
        requested = s["day"] if requested is None else requested
        s = temporal_snapshot(s, requested, known)
        rows = [e for e in s["exposures"] if e["closed_day"] is None and (not caller.startswith("team:") or s["deployments"][e["deployment_id"]]["team_id"] == caller[5:]) and (did is None or e["deployment_id"] == did) and (eco is None or e.get("ecosystem", "plain") == eco)]
        rows.sort(key=lambda e: (e["deployment_id"], e["advisory_id"]))
        if after is not None: rows = [e for e in rows if (e["deployment_id"], e["advisory_id"]) > tuple(after.split("/"))]
        page = rows[:limit]
        self.respond(200, {"exposures": [exposure_view(s, e) for e in page], "has_more": len(rows) > limit})

    def mutate(self, route, caller, ids, b, s, enforce_import_floor=True):
        if route == "release":
            b = obj(b, {"ecosystem", "package", "version", "day", "requires"}, {"package", "version", "day"})
            eco = ecosystem(b.get("ecosystem")); p = named(b["package"], NAME_RE); v = string(b["version"]); version(v, eco); d = integer(b["day"], 0)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            if any(x.get("ecosystem", "plain") == eco and x["package"] == p and version(x["version"], eco) == version(v, eco) for x in s["releases"]): fail(409, "already_released", "This package version has already been released.")
            Handler.validate_body(None, "release", b)
            requirements = [{"package": x["package"], "range": dict(x["range"])} for x in b.get("requires", [])]
            item = {"ecosystem": eco, "package": p, "version": v, "day": d, "requires": requirements}; s["releases"].append(item)
            return 201, {"release": item}
        if route == "advisory":
            b = obj(b, {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "day"}, {"advisory_id", "package", "ranges", "severity", "likelihood", "day"})
            eco = ecosystem(b.get("ecosystem")); aid = named(b["advisory_id"], ID_RE); p = named(b["package"], NAME_RE); d = integer(b["day"], 0)
            if not isinstance(b["ranges"], list) or not 1 <= len(b["ranges"]) <= 10: err_validation()
            ranges = []
            for r in b["ranges"]:
                r = obj(r, {"introduced", "fixed"}, {"introduced", "fixed"})
                lo = r["introduced"]; hi = r["fixed"]
                if lo is not None: version(lo, eco)
                if hi is not None: version(hi, eco)
                if lo is not None and hi is not None and version(lo, eco) >= version(hi, eco): err_validation()
                ranges.append({"introduced": lo, "fixed": hi})
            sev = integer(b["severity"], 0, 100); lik = integer(b["likelihood"], 0, 1000)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            if aid in s["advisories"] or aid in s["teams"] or aid in s["deployments"]:
                fail(409, "already_exists", "This advisory already exists.")
            a = {"advisory_id": aid, "ecosystem": eco, "package": p, "ranges": ranges, "severity": sev, "likelihood": lik,
                 "published_day": d, "exploited_day": None, "amended_day": None, "withdrawn_day": None}
            s["advisories"][aid] = a
            s.setdefault("advisory_history", {})[aid] = [{"kind": "published", "day": d, "sequence": s["sequence"] + 1,
                "ranges": deepcopy(ranges), "severity": sev, "withdrawn": False, "exploited_day": None}]
            for did in sorted(s["deployments"]): reconcile(s, did, d)
            return 201, {"advisory": a}
        if route == "exploit":
            b = obj(b, {"day", "since"}, {"day"}); d = integer(b["day"], 0)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            a = s["advisories"][ids["advisory_id"]]
            if a.get("withdrawn_day") is not None: fail(409, "withdrawn", "This advisory has been withdrawn.")
            since = integer(b.get("since", d), 0, d)
            if since < a["published_day"]: fail(409, "before_publication", "Exploitation cannot precede publication.")
            if a["exploited_day"] is not None: fail(409, "already_exploited", "This advisory has already been flagged exploited.")
            a["exploited_day"] = since
            s.setdefault("advisory_history", {}).setdefault(ids["advisory_id"], []).append({
                "kind": "exploited", "day": since, "request_day": d, "sequence": s["sequence"] + 1})
            return 200, {"advisory": a}
        if route == "amendment":
            b = obj(b, {"day", "ranges", "severity"}, {"day"}); d = integer(b["day"], 0)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            a = s["advisories"][ids["advisory_id"]]
            if a.get("withdrawn_day") is not None: fail(409, "withdrawn", "This advisory has been withdrawn.")
            ranges = deepcopy(b.get("ranges", a["ranges"]))
            if "ranges" in b:
                # Reuse the ecosystem-aware schema validation after the path advisory is known.
                Handler.validate_body(None, "amendment", b, a.get("ecosystem", "plain"))
            severity = integer(b.get("severity", a["severity"]), 0, 100)
            a["ranges"], a["severity"], a["amended_day"] = ranges, severity, d
            s.setdefault("advisory_history", {}).setdefault(ids["advisory_id"], []).append({
                "kind": "amended", "day": d, "sequence": s["sequence"] + 1,
                "ranges": deepcopy(ranges), "severity": severity})
            for did in sorted(s["deployments"]): reconcile(s, did, d)
            return 200, {"advisory": a}
        if route == "withdrawal":
            b = obj(b, {"day"}, {"day"}); d = integer(b["day"], 0)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            a = s["advisories"][ids["advisory_id"]]
            if a.get("withdrawn_day") is not None: fail(409, "withdrawn", "This advisory has been withdrawn.")
            a["withdrawn_day"] = d
            s.setdefault("advisory_history", {}).setdefault(ids["advisory_id"], []).append({
                "kind": "withdrawn", "day": d, "sequence": s["sequence"] + 1})
            for did in sorted(s["deployments"]): reconcile(s, did, d)
            return 200, {"advisory": a}
        if route == "scan":
            b = obj(b, {"day", "packages"}, {"day", "packages"}); d = integer(b["day"], 0)
            if not isinstance(b["packages"], list): err_validation()
            pkgs = {}
            for x in b["packages"]:
                x = obj(x, {"ecosystem", "package", "version"}, {"package", "version"})
                eco = ecosystem(x.get("ecosystem")); p = named(x["package"], NAME_RE); v = string(x["version"]); version(v, eco)
                key = package_key(eco, p)
                if key in pkgs: err_validation()
                pkgs[key] = v
            if enforce_import_floor and d < s.get("as_of_floor", 0):
                fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            if d < s["day"] - 14: fail(409, "stale_time", "The scan is more than 14 days behind the highest accepted day.")
            if any(not any(r.get("ecosystem", "plain") == k.split("\0", 1)[0] and r["package"] == k.split("\0", 1)[1] and version(r["version"], r.get("ecosystem", "plain")) == version(v, k.split("\0", 1)[0]) for r in s["releases"]) for k, v in pkgs.items()):
                fail(409, "unknown_release", "A package version has not been released.")
            dep = s["deployments"][ids["deployment_id"]]
            scans = dep.setdefault("scan_history", [])
            scans.append({"day": d, "packages": deepcopy(pkgs), "sequence": s["sequence"] + 1})
            scans.sort(key=lambda x: (x["day"], x["sequence"]))
            latest = max(scans, key=lambda x: (x["day"], x.get("sequence", 0)))
            dep["packages"] = deepcopy(latest["packages"]); dep["last_scan_day"] = latest["day"]
            if d == latest["day"]: reconcile(s, ids["deployment_id"], d)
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
            result = build_plan(temporal_snapshot(s, d), d, slots); s["plans"][str(d)] = result
            return 201, {"plan": result}
        if route == "yank":
            b = obj(b, {"ecosystem", "package", "version", "day"}, {"package", "version", "day"})
            eco = ecosystem(b.get("ecosystem")); p = named(b["package"], NAME_RE); v = string(b["version"]); version(v, eco); d = integer(b["day"], 0)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            released = next((r for r in s["releases"] if r.get("ecosystem", "plain") == eco and r["package"] == p and version(r["version"], eco) == version(v, eco)), None)
            if released is None: fail(409, "unknown_release", "A package version has not been released.")
            if any(y.get("ecosystem", "plain") == eco and y["package"] == p and version(y["version"], eco) == version(released["version"], eco) for y in s["yanks"]):
                fail(409, "already_yanked", "This release has already been yanked.")
            yank = {"ecosystem": eco, "package": p, "version": released["version"], "day": d}; s["yanks"].append(yank)
            return 200, {"yank": yank}
        if route == "freeze":
            b = obj(b, {"deployment_id", "from", "until", "day"}, {"deployment_id", "from", "until", "day"})
            did = named(b["deployment_id"], ID_RE); d = integer(b["day"], 0); start = integer(b["from"], d); end = integer(b["until"], start)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            dep = s["deployments"].get(did)
            if dep is None or (caller.startswith("team:") and dep["team_id"] != caller[5:]): fail(404, "not_found", "The requested resource was not found.")
            freeze = {"deployment_id": did, "from": start, "until": end, "day": d}; s["freezes"].append(freeze)
            return 201, {"freeze": freeze}
        if route == "acceptance":
            b = obj(b, {"deployment_id", "advisory_id", "until", "day"}, {"deployment_id", "advisory_id", "until", "day"})
            did, aid = named(b["deployment_id"], ID_RE), named(b["advisory_id"], ID_RE)
            d = integer(b["day"], 0); until = integer(b["until"], d)
            if d < s["day"]: fail(409, "stale_time", "The request day is earlier than the highest accepted day.")
            dep = s["deployments"].get(did)
            if dep is None or (caller.startswith("team:") and dep["team_id"] != caller[5:]):
                fail(404, "not_found", "The requested resource was not found.")
            advisory = s["advisories"].get(aid)
            current_view = temporal_snapshot(s, d)
            if advisory is None or advisory.get("withdrawn_day") is not None or not any(
                    e["deployment_id"] == did and e["advisory_id"] == aid and e["closed_day"] is None
                    for e in current_view["exposures"]):
                fail(409, "not_exposed", "The deployment has no open exposure to this advisory.")
            item = {"deployment_id": did, "advisory_id": aid, "from": d, "until": until}
            s.setdefault("acceptances", []).append(item)
            return 201, {"acceptance": item}
        fail(404, "not_found", "The requested resource was not found.")


def convert_stage1_state(old):
    st = deepcopy(old)
    st["format"] = 2
    st["yanks"], st["freezes"] = [], []
    for r in st["releases"]: r["ecosystem"] = "plain"
    for a in st["advisories"].values(): a["ecosystem"] = "plain"
    for dep in st["deployments"].values(): dep["packages"] = {package_key("plain", p): v for p, v in dep["packages"].items()}
    for e in st["exposures"]: e["ecosystem"] = "plain"
    for plan in st["plans"].values():
        for u in plan["upgrades"]: u["ecosystem"] = "plain"
    return st


def upgrade_stage2_state(old):
    """Validate through the Stage 3 contract, then add Stage 4 state fields."""
    try:
        stage3 = legacy_stage3.upgrade_stage2_state(old)
        legacy_stage3.validate_export_state(stage3)
    except legacy_stage3.ApiError:
        err_validation()
    return upgrade_stage3_state(stage3)


def upgrade_stage3_state(old):
    try:
        legacy_stage3.validate_export_state(old)
    except legacy_stage3.ApiError:
        err_validation()
    upgraded = deepcopy(old)
    upgraded["format"] = 4
    # A Stage 3 import starts a new service history at its current highest day.
    # Preserve any existing floor while preventing reads/scans before the import.
    upgraded["as_of_floor"] = max(upgraded.get("as_of_floor", 0), upgraded["day"])
    # Requests already present in a validated Stage 3 export belong to its
    # pre-import history. New Stage 4 requests must obey the imported floor.
    upgraded["import_floor_sequence"] = upgraded["sequence"]
    upgraded.setdefault("advisory_history", {})
    upgraded.setdefault("acceptances", [])
    sequence_by_scan = {}
    for _, rec in sorted(upgraded["idempotency"].items(), key=lambda item: item[1]["sequence"]):
        req = rec["request"]; route, ids, _, _ = Handler.route(None, req["path"], "POST")
        if route == "scan" and rec["status"] == 200:
            packages = {package_key(ecosystem(x.get("ecosystem")), x["package"]): x["version"]
                        for x in req["body"]["packages"]}
            sequence_by_scan.setdefault((ids["deployment_id"], req["body"]["day"], json_bytes(packages)), []).append(rec["sequence"])
    for did, dep in upgraded["deployments"].items():
        for scan in dep["scan_history"]:
            sequence = sequence_by_scan.get((did, scan["day"], json_bytes(scan["packages"])), [])
            scan["sequence"] = sequence.pop(0) if sequence else 0
        dep["scan_history"].sort(key=lambda x: (x["day"], x["sequence"]))
    for aid, advisory in upgraded["advisories"].items():
        advisory.setdefault("amended_day", None); advisory.setdefault("withdrawn_day", None)
        publication_sequence = next((rec["sequence"] for _, rec in sorted(upgraded["idempotency"].items(), key=lambda item: item[1]["sequence"])
                                     if rec["status"] == 201 and rec["request"]["path"] == "/advisories"
                                     and rec["request"]["body"].get("advisory_id") == aid), 0)
        history = [{"kind": "published", "day": advisory["published_day"], "sequence": publication_sequence,
                    "ranges": deepcopy(advisory["ranges"]), "severity": advisory["severity"],
                    "withdrawn": False, "exploited_day": None}]
        for _, rec in sorted(upgraded["idempotency"].items(), key=lambda item: item[1]["sequence"]):
            req = rec["request"]; route, ids, _, _ = Handler.route(None, req["path"], "POST")
            if route == "exploit" and ids["advisory_id"] == aid and rec["status"] == 200:
                history.append({"kind": "exploited", "day": req["body"].get("since", req["body"]["day"]),
                                "request_day": req["body"]["day"], "sequence": rec["sequence"]})
        upgraded["advisory_history"][aid] = history
    return upgraded


def _obsolete_upgrade_stage2_state(old):
    """Legacy Stage 2 normalization retained below for reference only."""
    expected = set(fresh_state())
    stage2_keys = expected - {"as_of_floor"}
    if not isinstance(old, dict) or set(old) != stage2_keys or old.get("format") != 2:
        err_validation()
    if not isinstance(old.get("teams"), dict) or not isinstance(old.get("deployments"), dict) or not isinstance(old.get("idempotency"), dict) or not isinstance(old.get("releases"), list):
        err_validation()
    upgraded = deepcopy(old)
    upgraded["format"] = 3
    upgraded["as_of_floor"] = integer(old.get("day"), 0)
    for dep in upgraded["deployments"].values():
        if not isinstance(dep, dict) or set(dep) != {"deployment_id", "team_id", "criticality", "windows", "packages", "last_scan_day", "history"}:
            err_validation()
        dep["scan_history"] = []
    if any(not isinstance(record, dict) or isinstance(record.get("sequence"), bool) or not isinstance(record.get("sequence"), int)
           for record in upgraded["idempotency"].values()):
        err_validation()
    for _, record in sorted(upgraded["idempotency"].items(), key=lambda item: item[1].get("sequence", 0)):
        request = record.get("request")
        if not isinstance(request, dict) or not isinstance(request.get("path"), str):
            err_validation()
        route, ids, _, _ = Handler.route(None, request["path"], "POST")
        if route != "scan" or record.get("status") != 200:
            continue
        request_body = request.get("body", {})
        if not isinstance(request_body, dict) or not isinstance(request_body.get("packages"), list) or "day" not in request_body:
            err_validation()
        if ids["deployment_id"] not in upgraded["deployments"]:
            err_validation()
        if any(not isinstance(item, dict) or not {"package", "version"}.issubset(item) for item in request_body["packages"]):
            err_validation()
        packages = {package_key(ecosystem(item.get("ecosystem")), item["package"]): item["version"]
                    for item in request_body.get("packages", [])}
        upgraded["deployments"][ids["deployment_id"]]["scan_history"].append(
            {"day": request_body["day"], "packages": packages})
    for release in upgraded["releases"]:
        if not isinstance(release, dict) or set(release) != {"ecosystem", "package", "version", "day"}:
            err_validation()
        release["requires"] = []
    return upgraded


def cached_response_matches(expected, recorded, route, request):
    if expected == recorded:
        return True
    body = request.get("body", {})
    if route in ("release", "advisory", "exploit"):
        legacy = deepcopy(expected)
        key = "release" if route == "release" else "advisory"
        if route in ("advisory", "exploit") and isinstance(legacy.get(key), dict):
            legacy[key].pop("amended_day", None); legacy[key].pop("withdrawn_day", None)
        if route == "release" and "requires" not in body and isinstance(legacy.get(key), dict):
            legacy[key].pop("requires", None)
        if "ecosystem" not in body and isinstance(legacy.get(key), dict):
            without_ecosystem = deepcopy(legacy)
            without_ecosystem[key].pop("ecosystem", None)
            if without_ecosystem == recorded:
                return True
        return legacy == recorded
    if route == "scan" and all("ecosystem" not in item for item in body.get("packages", [])):
        legacy = deepcopy(expected)
        deployment = legacy.get("deployment")
        if isinstance(deployment, dict) and isinstance(deployment.get("packages"), list):
            for package in deployment["packages"]:
                package.pop("ecosystem", None)
        return legacy == recorded
    if route == "plan":
        legacy = deepcopy(expected)
        plan = legacy.get("plan")
        if isinstance(plan, dict) and isinstance(plan.get("upgrades"), list):
            for upgrade in plan["upgrades"]:
                upgrade.pop("ecosystem", None)
        return legacy == recorded
    if route == "change":
        legacy = deepcopy(expected)
        deployment = legacy.get("deployment")
        if isinstance(deployment, dict) and isinstance(deployment.get("packages"), list):
            for package in deployment["packages"]:
                package.pop("ecosystem", None)
        return legacy == recorded
    return False


def replay_import_history(st, records, through_day=None):
    """Rebuild operation-dependent state and responses from the ordered request log."""
    replay = fresh_state()
    replay["teams"] = deepcopy(st["teams"])
    replay["as_of_floor"] = st.get("as_of_floor", 0)
    import_floor_sequence = st.get("import_floor_sequence", 0)
    replay["import_floor_sequence"] = import_floor_sequence
    # Token issuance is stateful too. Recover the initial token set by removing
    # every successful issuance from used_tokens, then seed unmodified targets
    # from their final values and assign the remaining initial tokens to targets
    # whose token was rotated. Replaying /tokens will then prove both the final
    # authorization map and the complete used-token history.
    targets = {"role:" + role: token for role, token in st["role_tokens"].items()}
    targets.update({"team:" + tid: record["token"] for tid, record in st["teams"].items()})
    issued_by_target = {}
    issued_tokens = []
    for _, record in records:
        request = record["request"]
        route, _, _, _ = Handler.route(None, request["path"], "POST")
        if route != "tokens" or record["status"] != 200:
            continue
        body = request["body"]
        selector = next(k for k in ("team_id", "role", "feed", "scanner") if k in body)
        target = body[selector] if selector in ("team_id", "role") else selector
        target = ("team:" + target) if selector == "team_id" else ("role:" + target)
        issued_by_target.setdefault(target, []).append(body["token"])
        issued_tokens.append(body["token"])
    if len(issued_tokens) != len(set(issued_tokens)):
        err_validation()
    initial_tokens = set(st["used_tokens"]) - set(issued_tokens)
    if len(initial_tokens) != len(targets):
        err_validation()
    rotated = set(issued_by_target)
    for target, current in targets.items():
        if target in rotated:
            if issued_by_target[target][-1] != current:
                err_validation()
        else:
            if current not in initial_tokens:
                err_validation()
            initial_tokens.remove(current)
    if len(initial_tokens) != len(rotated):
        err_validation()
    for target, token in zip(sorted(rotated), sorted(initial_tokens)):
        targets[target] = token
    replay["role_tokens"] = {role: targets["role:" + role] for role in st["role_tokens"]}
    for tid in replay["teams"]:
        replay["teams"][tid]["token"] = targets["team:" + tid]
    replay["used_tokens"] = sorted(set(st["used_tokens"]) - set(issued_tokens))
    for did, dep in st["deployments"].items():
        initial = deepcopy(dep["history"][0])
        replay["deployments"][did] = {
            "deployment_id": did,
            "team_id": dep["team_id"],
            "criticality": initial["criticality"],
            "windows": initial["windows"],
            "packages": {},
            "last_scan_day": None,
            "history": [initial],
            "scan_history": [],
        }

    for sequence, (idem_key, record) in enumerate(records, 1):
        request = record["request"]
        route, ids, _, _ = Handler.route(None, request["path"], "POST")
        caller = idem_key.partition("\0")[0]
        day = request["body"].get("day")
        if through_day is not None and isinstance(day, int) and not isinstance(day, bool) and day > through_day:
            continue
        if through_day is not None and record["status"] >= 400:
            # Failed requests have no state effect. Do not let a stale-time
            # refusal become successful merely because later-day writes are
            # omitted from this historical projection.
            continue
        trial = deepcopy(replay)
        try:
            if (sequence > import_floor_sequence and route == "scan" and record["status"] == 409
                    and record["body"].get("error", {}).get("code") == "stale_time"
                    and isinstance(day, int) and not isinstance(day, bool)
                    and day < replay.get("as_of_floor", 0)):
                # Imported-history floor refusals are replayed as refusals even though
                # reconstructing pre-import scans must temporarily ignore that floor.
                status = 409
                response = {"error": {"code": "stale_time",
                                      "message": "The request day is earlier than the highest accepted day."}}
            else:
                status, response = Handler.mutate(
                    None, route, caller, ids, request["body"], trial,
                    enforce_import_floor=sequence > import_floor_sequence)
        except ApiError as error:
            status, response = error.status, {"error": {"code": error.code, "message": error.message}}
        if route == "plan" and status == record["status"] == 201 and day <= replay.get("as_of_floor", 0):
            legacy = {key: deepcopy(replay[key]) for key in legacy_stage3.fresh_state()}
            legacy["format"] = 3
            for deployment in legacy["deployments"].values():
                for scan in deployment["scan_history"]: scan.pop("sequence", None)
            for advisory in legacy["advisories"].values():
                advisory.pop("amended_day", None); advisory.pop("withdrawn_day", None)
            legacy_result = legacy_stage3.build_plan(legacy, day, request["body"]["slots"])
            legacy_response = {"plan": legacy_result}
            if cached_response_matches(legacy_response, record["body"], "plan", request):
                status, response = record["status"], record["body"]
                trial["plans"][str(day)] = legacy_result
        if (status, response) != (record["status"], record["body"]):
            if status != record["status"] or not cached_response_matches(response, record["body"], route, request):
                err_validation()
        if status in (200, 201):
            replay = trial
        replay["sequence"] = sequence
        replay["idempotency"][idem_key] = deepcopy(record)
        if status in (200, 201) and isinstance(day, int) and not isinstance(day, bool):
            replay["day"] = max(replay["day"], day)

    if through_day is not None:
        replay["day"] = through_day
        return replay

    for name in ("day", "teams", "deployments", "role_tokens", "releases", "advisories",
                 "exposures", "plans", "used_tokens", "sequence", "yanks", "freezes",
                 "advisory_history", "acceptances", "import_floor_sequence"):
        if replay[name] != st[name]:
            err_validation()


def validate_stage4_state(st):
    """Validate a Stage 4 snapshot by replaying its complete ordered operation log."""
    if not isinstance(st, dict) or set(st) != set(fresh_state()) or st.get("format") != 4:
        err_validation()
    json_bytes(st)
    day = integer(st.get("day"), 0)
    integer(st.get("as_of_floor"), 0, day)
    for name, typ in (("teams", dict), ("deployments", dict), ("role_tokens", dict),
                      ("releases", list), ("advisories", dict), ("exposures", list),
                      ("plans", dict), ("idempotency", dict), ("used_tokens", list),
                      ("yanks", list), ("freezes", list), ("advisory_history", dict),
                      ("acceptances", list)):
        if not isinstance(st.get(name), typ): err_validation()
    if set(st["role_tokens"]) != {"feed", "scanner", "ops"}: err_validation()
    for role, token in st["role_tokens"].items():
        if not isinstance(role, str): err_validation()
        string(token)
    used = st["used_tokens"]
    if any(not isinstance(token, str) or not token for token in used) or len(used) != len(set(used)):
        err_validation()
    for tid, record in st["teams"].items():
        named(tid, ID_RE)
        if not isinstance(record, dict) or set(record) != {"token"}: err_validation()
        string(record["token"])
    for did, dep in st["deployments"].items():
        named(did, ID_RE)
        if not isinstance(dep, dict) or dep.get("deployment_id") != did or dep.get("team_id") not in st["teams"]:
            err_validation()
        integer(dep.get("criticality"), 1, 5); windows_valid(dep.get("windows"))
        if not isinstance(dep.get("history"), list) or not dep["history"] or not isinstance(dep.get("scan_history"), list):
            err_validation()
        if dep["history"][0].get("day") != 0: err_validation()
        for entry in dep["history"]:
            if not isinstance(entry, dict) or set(entry) != {"day", "criticality", "windows"}: err_validation()
            integer(entry["day"], 0, day); integer(entry["criticality"], 1, 5); windows_valid(entry["windows"])
        previous = (-1, -1)
        for scan in dep["scan_history"]:
            if not isinstance(scan, dict) or set(scan) != {"day", "packages", "sequence"} or not isinstance(scan["packages"], dict): err_validation()
            scan_day = integer(scan["day"], 0, day); sequence = integer(scan["sequence"], 0, st.get("sequence", 0))
            if (scan_day, sequence) < previous: err_validation()
            previous = (scan_day, sequence)
            for key, value in scan["packages"].items():
                if not isinstance(key, str) or key.count("\0") != 1: err_validation()
                eco, package = key.split("\0", 1); ecosystem(eco); named(package, NAME_RE); version(value, eco)
    if any(not isinstance(history, list) for history in st["advisory_history"].values()): err_validation()
    for aid, advisory in st["advisories"].items():
        named(aid, ID_RE)
        if not isinstance(advisory, dict) or advisory.get("advisory_id") != aid: err_validation()
        if set(advisory) != {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood",
                            "published_day", "exploited_day", "amended_day", "withdrawn_day"}: err_validation()
        eco = ecosystem(advisory["ecosystem"]); named(advisory["package"], NAME_RE)
        integer(advisory["severity"], 0, 100); integer(advisory["likelihood"], 0, 1000)
        integer(advisory["published_day"], 0, day)
        if advisory["exploited_day"] is not None: integer(advisory["exploited_day"], advisory["published_day"], day)
        if advisory["amended_day"] is not None: integer(advisory["amended_day"], advisory["published_day"], day)
        if advisory["withdrawn_day"] is not None: integer(advisory["withdrawn_day"], advisory["published_day"], day)
        if not isinstance(advisory["ranges"], list) or not advisory["ranges"]: err_validation()
        for rg in advisory["ranges"]:
            if not isinstance(rg, dict) or set(rg) != {"introduced", "fixed"}: err_validation()
            if rg["introduced"] is not None: version(rg["introduced"], eco)
            if rg["fixed"] is not None: version(rg["fixed"], eco)
            if rg["introduced"] is not None and rg["fixed"] is not None and version(rg["introduced"], eco) >= version(rg["fixed"], eco): err_validation()
    integer(st.get("sequence"), 0)
    if st["sequence"] != len(st["idempotency"]): err_validation()
    records = sorted(st["idempotency"].items(), key=lambda pair: pair[1].get("sequence", 0) if isinstance(pair[1], dict) else 0)
    accepted_day = 0
    for index, (idem_key, rec) in enumerate(records, 1):
        if not isinstance(idem_key, str) or "\0" not in idem_key: err_validation()
        caller, _, key = idem_key.partition("\0")
        role = caller.split(":", 1)[0]
        if not key or role not in ("feed", "scanner", "ops", "team") or (role == "team" and caller[5:] not in st["teams"]): err_validation()
        if not isinstance(rec, dict) or set(rec) != {"hash", "status", "body", "request", "sequence"} or rec["sequence"] != index: err_validation()
        integer(rec["status"], 100, 599)
        if not isinstance(rec["hash"], str) or not re.fullmatch(r"[0-9a-f]{64}", rec["hash"]): err_validation()
        req = rec["request"]
        if not isinstance(req, dict) or set(req) != {"method", "path", "body"} or req["method"] != "POST" or not isinstance(req["path"], str) or not isinstance(req["body"], dict): err_validation()
        route, _, allowed, mutating = Handler.route(None, req["path"], "POST")
        if route is None or not mutating or role not in allowed or rec["hash"] != idempotency_hash("POST", req["path"], req["body"]): err_validation()
        if not isinstance(rec["body"], dict): err_validation()
        request_day = req["body"].get("day")
        if rec["status"] in (200, 201) and isinstance(request_day, int) and not isinstance(request_day, bool):
            accepted_day = max(accepted_day, request_day)
    if accepted_day != day: err_validation()
    replay_import_history(st, records)


def validate_export_state(st):
    """Validate a Stage 4 export by reconstructing it from its accepted request log."""
    try:
        if isinstance(st, dict) and st.get("format") == 4:
            stage4_history = False
            seen_day = 0
            for rec in sorted(st.get("idempotency", {}).values(), key=lambda x: x.get("sequence", 0) if isinstance(x, dict) else 0):
                req = rec.get("request", {}) if isinstance(rec, dict) else {}
                route, _, _, _ = Handler.route(None, req.get("path", ""), "POST")
                body = req.get("body", {})
                request_day = body.get("day") if isinstance(body, dict) else None
                if route in ("amendment", "withdrawal", "acceptance"):
                    stage4_history = True
                if route == "scan" and isinstance(request_day, int) and not isinstance(request_day, bool) and request_day < seen_day:
                    stage4_history = True
                if route == "exploit" and isinstance(body, dict) and body.get("since", request_day) != request_day:
                    stage4_history = True
                if rec.get("status") in (200, 201) and isinstance(request_day, int) and not isinstance(request_day, bool):
                    seen_day = max(seen_day, request_day)
            if not stage4_history:
                if st.get("acceptances") != []: err_validation()
                scan_sequences = {}
                for idem_key, rec in st.get("idempotency", {}).items():
                    req = rec.get("request", {})
                    route, ids, _, _ = Handler.route(None, req.get("path", ""), "POST")
                    if route == "scan" and rec.get("status") == 200:
                        packages = {package_key(ecosystem(item.get("ecosystem")), item["package"]): item["version"]
                                    for item in req["body"]["packages"]}
                        scan_sequences.setdefault((ids["deployment_id"], req["body"]["day"], json_bytes(packages)), []).append(rec["sequence"])
                for did, dep in st.get("deployments", {}).items():
                    for scan in dep.get("scan_history", []):
                        sequence = scan_sequences.get((did, scan.get("day"), json_bytes(scan.get("packages"))), [])
                        expected_sequence = sequence.pop(0) if sequence else 0
                        if scan.get("sequence") != expected_sequence: err_validation()
                expected_advisory_history = {}
                for aid, advisory in st.get("advisories", {}).items():
                    pub_sequence = 0
                    history = [{"kind": "published", "day": advisory["published_day"], "sequence": 0,
                                "ranges": deepcopy(advisory["ranges"]), "severity": advisory["severity"],
                                "withdrawn": False, "exploited_day": None}]
                    for _, rec in sorted(st["idempotency"].items(), key=lambda pair: pair[1]["sequence"]):
                        req = rec["request"]; route, ids, _, _ = Handler.route(None, req["path"], "POST")
                        if route == "advisory" and req["body"].get("advisory_id") == aid and rec["status"] == 201:
                            pub_sequence = rec["sequence"]
                        elif route == "exploit" and ids["advisory_id"] == aid and rec["status"] == 200:
                            history.append({"kind": "exploited", "day": req["body"].get("since", req["body"]["day"]),
                                            "request_day": req["body"]["day"], "sequence": rec["sequence"]})
                    history[0]["sequence"] = pub_sequence
                    expected_advisory_history[aid] = history
                if st.get("advisory_history") != expected_advisory_history: err_validation()
                old = deepcopy(st); old["format"] = 3
                old.pop("import_floor_sequence", None)
                old.pop("advisory_history", None); old.pop("acceptances", None)
                for dep in old["deployments"].values():
                    for scan in dep["scan_history"]: scan.pop("sequence", None)
                for advisory in old["advisories"].values():
                    advisory.pop("amended_day", None); advisory.pop("withdrawn_day", None)
                for rec in old["idempotency"].values():
                    response = rec.get("body", {})
                    advisory = response.get("advisory") if isinstance(response, dict) else None
                    if isinstance(advisory, dict):
                        advisory.pop("amended_day", None); advisory.pop("withdrawn_day", None)
                legacy_stage3.validate_export_state(old)
                return
            validate_stage4_state(st)
            return
        if not isinstance(st, dict) or set(st) != set(fresh_state()) or st.get("format") != 4: err_validation()
        day = integer(st.get("day"), 0)
        integer(st.get("as_of_floor"), 0, day)
        integer(st.get("import_floor_sequence"), 0, st.get("sequence", 0))
        for name, typ in (("teams", dict), ("deployments", dict), ("role_tokens", dict), ("releases", list),
                          ("advisories", dict), ("exposures", list), ("plans", dict), ("idempotency", dict),
                          ("used_tokens", list), ("yanks", list), ("freezes", list)):
            if not isinstance(st[name], typ): err_validation()
        if set(st["role_tokens"]) != {"feed", "scanner", "ops"}: err_validation()
        used = st["used_tokens"]
        if any(not isinstance(t, str) or not t for t in used) or len(used) != len(set(used)): err_validation()
        current = list(st["role_tokens"].values()); ids = set(st["teams"])
        for tid, record in st["teams"].items():
            named(tid, ID_RE)
            if not isinstance(record, dict) or set(record) != {"token"}: err_validation()
            current.append(string(record["token"]))
        if len(current) != len(set(current)) or any(t not in used for t in current): err_validation()
        for did, dep in st["deployments"].items():
            named(did, ID_RE)
            if did in ids or not isinstance(dep, dict) or set(dep) != {"deployment_id", "team_id", "criticality", "windows", "packages", "last_scan_day", "history", "scan_history"}: err_validation()
            if dep["deployment_id"] != did or dep["team_id"] not in st["teams"]: err_validation()
            ids.add(did)
            integer(dep["criticality"], 1, 5); windows_valid(dep["windows"])
            if not isinstance(dep["packages"], dict) or not isinstance(dep["history"], list) or not dep["history"] or not isinstance(dep["scan_history"], list): err_validation()
            if dep["last_scan_day"] is not None: integer(dep["last_scan_day"], 0, day)
            for key, v in dep["packages"].items():
                if not isinstance(key, str) or key.count("\0") != 1: err_validation()
                eco, pkg = key.split("\0"); ecosystem(eco); named(pkg, NAME_RE); version(v, eco)
            prior = -1
            for h in dep["history"]:
                if not isinstance(h, dict) or set(h) != {"day", "criticality", "windows"}: err_validation()
                hd = integer(h["day"], 0, day); integer(h["criticality"], 1, 5); windows_valid(h["windows"])
                if hd < prior: err_validation()
                prior = hd
            if dep["history"][0]["day"] != 0 or dep["history"][-1]["criticality"] != dep["criticality"] or dep["history"][-1]["windows"] != dep["windows"]: err_validation()
            scan_prior = -1
            for scan in dep["scan_history"]:
                if not isinstance(scan, dict) or set(scan) != {"day", "packages"} or not isinstance(scan["packages"], dict): err_validation()
                scan_day = integer(scan["day"], 0, day)
                if scan_day < scan_prior: err_validation()
                scan_prior = scan_day
                for key, value in scan["packages"].items():
                    if not isinstance(key, str) or key.count("\0") != 1: err_validation()
                    eco, pkg = key.split("\0"); ecosystem(eco); named(pkg, NAME_RE); version(value, eco)
            if dep["scan_history"]:
                if dep["last_scan_day"] != dep["scan_history"][-1]["day"] or dep["packages"] != dep["scan_history"][-1]["packages"]: err_validation()
            elif dep["last_scan_day"] is not None or dep["packages"]: err_validation()
        releases = []
        for r in st["releases"]:
            if not isinstance(r, dict) or set(r) != {"ecosystem", "package", "version", "day", "requires"}: err_validation()
            eco = ecosystem(r["ecosystem"]); named(r["package"], NAME_RE); version(r["version"], eco); integer(r["day"], 0, day)
            if not isinstance(r["requires"], list) or len(r["requires"]) > 10: err_validation()
            required_packages = set()
            for requirement in r["requires"]:
                if not isinstance(requirement, dict) or set(requirement) != {"package", "range"}: err_validation()
                target = named(requirement["package"], NAME_RE)
                if target == r["package"] or target in required_packages: err_validation()
                required_packages.add(target)
                rg = requirement["range"]
                if not isinstance(rg, dict) or set(rg) != {"introduced", "fixed"}: err_validation()
                lo, hi = rg["introduced"], rg["fixed"]
                if lo is not None: version(lo, eco)
                if hi is not None: version(hi, eco)
                if lo is not None and hi is not None and version(lo, eco) >= version(hi, eco): err_validation()
            if any(x["ecosystem"] == eco and x["package"] == r["package"] and version(x["version"], eco) == version(r["version"], eco) for x in releases): err_validation()
            releases.append(r)
        def has_release(eco, pkg, v):
            return any(r["ecosystem"] == eco and r["package"] == pkg and version(r["version"], eco) == version(v, eco) for r in releases)
        def release_by(eco, pkg, v, at_day):
            return any(r["ecosystem"] == eco and r["package"] == pkg and r["day"] <= at_day and version(r["version"], eco) == version(v, eco) for r in releases)
        for dep in st["deployments"].values():
            if dep["last_scan_day"] is not None:
                for key, v in dep["packages"].items():
                    eco, pkg = key.split("\0")
                    if not release_by(eco, pkg, v, dep["last_scan_day"]): err_validation()
        for aid, a in st["advisories"].items():
            named(aid, ID_RE)
            if aid in ids or not isinstance(a, dict) or set(a) != {"advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood", "published_day", "exploited_day"} or a["advisory_id"] != aid: err_validation()
            ids.add(aid)
            eco = ecosystem(a["ecosystem"]); named(a["package"], NAME_RE); integer(a["severity"], 0, 100); integer(a["likelihood"], 0, 1000); integer(a["published_day"], 0, day)
            if a["exploited_day"] is not None: integer(a["exploited_day"], a["published_day"], day)
            if not isinstance(a["ranges"], list) or not 1 <= len(a["ranges"]) <= 10: err_validation()
            for rg in a["ranges"]:
                if not isinstance(rg, dict) or set(rg) != {"introduced", "fixed"}: err_validation()
                lo, hi = rg["introduced"], rg["fixed"]
                if lo is not None: version(lo, eco)
                if hi is not None: version(hi, eco)
                if lo is not None and hi is not None and version(lo, eco) >= version(hi, eco): err_validation()
        yanked = []
        for y in st["yanks"]:
            if not isinstance(y, dict) or set(y) != {"ecosystem", "package", "version", "day"}: err_validation()
            eco = ecosystem(y["ecosystem"]); named(y["package"], NAME_RE); version(y["version"], eco); integer(y["day"], 0, day)
            r = next((x for x in releases if x["ecosystem"] == eco and x["package"] == y["package"] and version(x["version"], eco) == version(y["version"], eco)), None)
            if r is None or r["version"] != y["version"] or y["day"] < r["day"] or any(x["ecosystem"] == eco and x["package"] == y["package"] and version(x["version"], eco) == version(y["version"], eco) for x in yanked): err_validation()
            yanked.append(y)
        for f in st["freezes"]:
            if not isinstance(f, dict) or set(f) != {"deployment_id", "from", "until", "day"} or f["deployment_id"] not in st["deployments"]: err_validation()
            fd = integer(f["day"], 0, day); start = integer(f["from"], fd); integer(f["until"], start)
        active, histories = set(), {}
        for e in st["exposures"]:
            if not isinstance(e, dict) or set(e) != {"deployment_id", "advisory_id", "ecosystem", "package", "version", "opened_day", "fix_by", "closed_day"}: err_validation()
            did, aid = e["deployment_id"], e["advisory_id"]
            if did not in st["deployments"] or aid not in st["advisories"]: err_validation()
            eco = ecosystem(e["ecosystem"]); a = st["advisories"][aid]; named(e["package"], NAME_RE); version(e["version"], eco)
            opened = integer(e["opened_day"], 0, day); integer(e["fix_by"], opened)
            if eco != a["ecosystem"] or e["package"] != a["package"] or not inside(e["version"], a["ranges"], eco) or opened < a["published_day"] or e["fix_by"] != opened + severity_days(a["severity"]) or not release_by(eco, e["package"], e["version"], opened): err_validation()
            if e["closed_day"] is not None: integer(e["closed_day"], opened, day)
            pair = (did, aid); old = histories.get(pair)
            if old is not None and (old["closed_day"] is None or old["closed_day"] > opened): err_validation()
            histories[pair] = e
            if e["closed_day"] is None:
                if pair in active or st["deployments"][did]["packages"].get(package_key(eco, e["package"])) != e["version"]: err_validation()
                active.add(pair)
        expected = set()
        for did, dep in st["deployments"].items():
            for aid, a in st["advisories"].items():
                eco = a["ecosystem"]; cur = dep["packages"].get(package_key(eco, a["package"]))
                if cur is not None and inside(cur, a["ranges"], eco): expected.add((did, aid))
        if active != expected: err_validation()
        for key, p in st["plans"].items():
            d = integer(int(key), 0, day)
            if str(d) != key: err_validation()
            if not isinstance(p, dict) or set(p) != {"day", "slots", "upgrades"} or p["day"] != d: err_validation()
            slots = integer(p["slots"], 0, 1000)
            if not isinstance(p["upgrades"], list): err_validation()
            used_slots, pairs = set(), set()
            for u in p["upgrades"]:
                if not isinstance(u, dict) or set(u) != {"deployment_id", "ecosystem", "package", "version"}: err_validation()
                eco = ecosystem(u["ecosystem"]); did = u["deployment_id"]; pkg = named(u["package"], NAME_RE); version(u["version"], eco)
                if did not in st["deployments"] or (did, eco, pkg) in pairs or not has_release(eco, pkg, u["version"]): err_validation()
                rel = next(r for r in releases if r["ecosystem"] == eco and r["package"] == pkg and version(r["version"], eco) == version(u["version"], eco))
                if rel["version"] != u["version"] or rel["day"] > d or any(y["ecosystem"] == eco and y["package"] == pkg and y["day"] <= d and version(y["version"], eco) == version(u["version"], eco) for y in yanked): err_validation()
                if any(f["deployment_id"] == did and f["from"] <= d <= f["until"] for f in st["freezes"]): err_validation()
                hist = [h for h in st["deployments"][did]["history"] if h["day"] <= d]
                meta = hist[-1] if hist else st["deployments"][did]["history"][0]
                if d % 7 not in meta["windows"]: err_validation()
                pairs.add((did, eco, pkg)); used_slots.add(("plain", did, pkg, u["version"]) if eco == "plain" else (eco, pkg, u["version"]))
            if len(used_slots) > slots: err_validation()
        limit = integer(st["sequence"], 0); records = sorted(st["idempotency"].items(), key=lambda item: item[1].get("sequence", 0) if isinstance(item[1], dict) else 0)
        if len(records) != limit: err_validation()
        release_sequences = {}
        for _, rec in records:
            if isinstance(rec, dict) and rec.get("status") == 201 and isinstance(rec.get("request"), dict) and rec["request"].get("path") == "/releases":
                rb = rec["request"].get("body", {}); eco = ecosystem(rb.get("ecosystem"))
                release_sequences.setdefault((eco, rb.get("package"), rb.get("version")), []).append(rec.get("sequence"))
        def released_after(eco, pkg, v, seq):
            for (rec_eco, rec_pkg, rec_v), seqs in release_sequences.items():
                if rec_eco == eco and rec_pkg == pkg and version(rec_v, eco) == version(v, eco) and any(n > seq for n in seqs):
                    return True
            return False
        accepted = 0
        for seq, (idem_key, rec) in enumerate(records, 1):
            if not isinstance(idem_key, str) or "\0" not in idem_key: err_validation()
            caller, _, key = idem_key.partition("\0"); role = caller.split(":", 1)[0]
            if not key or role not in ("feed", "scanner", "ops", "team") or (role == "team" and caller[5:] not in st["teams"]): err_validation()
            if not isinstance(rec, dict) or set(rec) != {"hash", "status", "body", "request", "sequence"} or rec["sequence"] != seq or not isinstance(rec["hash"], str) or not re.fullmatch(r"[0-9a-f]{64}", rec["hash"]): err_validation()
            status = integer(rec["status"], 100, 599); response, req = rec["body"], rec["request"]
            if not isinstance(response, dict) or not isinstance(req, dict) or set(req) != {"method", "path", "body"} or req["method"] != "POST" or not isinstance(req["path"], str) or not isinstance(req["body"], dict): err_validation()
            route, ids, allowed, mutating = Handler.route(None, req["path"], "POST")
            if route is None or not mutating or role not in allowed or rec["hash"] != idempotency_hash("POST", req["path"], req["body"]): err_validation()
            Handler.validate_body(None, route, req["body"]); reqday = req["body"].get("day")
            if status in (200, 201) and isinstance(reqday, int) and not isinstance(reqday, bool): accepted = max(accepted, reqday)
            if status >= 400:
                if set(response) != {"error"} or not isinstance(response["error"], dict) or set(response["error"]) != {"code", "message"}: err_validation()
                code = response["error"]["code"]
                if code == "stale_time":
                    if status != 409 or response["error"]["message"] != "The request day is earlier than the highest accepted day." or reqday is None or reqday >= accepted: err_validation()
                elif route in ("scan", "yank") and code == "unknown_release":
                    if status != 409 or response["error"]["message"] != "A package version has not been released." or reqday is None or reqday < accepted: err_validation()
                    items = req["body"]["packages"] if route == "scan" else [req["body"]]
                    if not any(not has_release(ecosystem(x.get("ecosystem")), x["package"], x["version"]) or released_after(ecosystem(x.get("ecosystem")), x["package"], x["version"], seq) for x in items): err_validation()
                else:
                    try: Handler.mutate(None, route, caller, ids, req["body"], deepcopy(st))
                    except ApiError as e:
                        if (status, response) != (e.status, {"error": {"code": e.code, "message": e.message}}): err_validation()
                    else: err_validation()
                continue
            if route == "release":
                eco = ecosystem(req["body"].get("ecosystem")); expected_rel = {"ecosystem": eco, "package": req["body"]["package"], "version": req["body"]["version"], "day": reqday, "requires": deepcopy(req["body"].get("requires", []))}
                if status != 201 or not cached_response_matches({"release": expected_rel}, response, route, req) or not has_release(eco, expected_rel["package"], expected_rel["version"]): err_validation()
            elif route == "advisory":
                aid = req["body"]["advisory_id"]
                expected_adv = dict(st["advisories"].get(aid, {}), exploited_day=None)
                rb = req["body"]; eco = ecosystem(rb.get("ecosystem"))
                if status != 201 or not cached_response_matches({"advisory": expected_adv}, response, route, req) or expected_adv.get("ecosystem") != eco or expected_adv.get("package") != rb["package"] or expected_adv.get("ranges") != rb["ranges"] or expected_adv.get("severity") != rb["severity"] or expected_adv.get("likelihood") != rb["likelihood"] or expected_adv.get("published_day") != reqday: err_validation()
            elif route == "exploit":
                aid = ids["advisory_id"]
                if status != 200 or not cached_response_matches({"advisory": st["advisories"].get(aid)}, response, route, req) or response.get("advisory", {}).get("exploited_day") != reqday: err_validation()
            elif route == "plan":
                plan = response.get("plan")
                expected_plan = st["plans"].get(str(reqday))
                if status != 201 or not cached_response_matches({"plan": expected_plan}, response, route, req) or plan.get("slots") != req["body"]["slots"]: err_validation()
            elif route == "yank":
                eco = ecosystem(req["body"].get("ecosystem")); y = response.get("yank")
                expected_y = next((y for y in st["yanks"] if y["ecosystem"] == eco and y["package"] == req["body"]["package"] and y["day"] == reqday and version(y["version"], eco) == version(req["body"]["version"], eco)), None)
                if status != 200 or y != expected_y: err_validation()
            elif route == "freeze":
                f = req["body"]
                expected_f = {k: f[k] for k in ("deployment_id", "from", "until", "day")}
                if status != 201 or response.get("freeze") != expected_f or expected_f not in st["freezes"]: err_validation()
                if role == "team" and st["deployments"][f["deployment_id"]]["team_id"] != caller[5:]: err_validation()
            elif route == "tokens":
                body = req["body"]; selector = next(k for k in ("team_id", "role", "feed", "scanner") if k in body)
                target = body[selector] if selector in ("team_id", "role") else selector
                if status != 200 or set(response) != {"token"} or response["token"] != {"team_id": target, "day": reqday}: err_validation()
            elif route in ("scan", "change"):
                view = response.get("deployment")
                if status != 200 or not isinstance(view, dict) or view.get("deployment_id") != ids["deployment_id"]: err_validation()
                dep = st["deployments"][ids["deployment_id"]]
                if view.get("team_id") != dep["team_id"] or not isinstance(view.get("packages"), list) or view.get("last_scan_day") != reqday and route == "scan": err_validation()
                expected_pkgs = []
                if route == "scan":
                    expected_pkgs = sorted(({"ecosystem": ecosystem(x.get("ecosystem")), "package": x["package"], "version": x["version"]} for x in req["body"]["packages"]), key=lambda x: (x["ecosystem"], x["package"]))
                    legacy_pkgs = [{"package": x["package"], "version": x["version"]} for x in expected_pkgs]
                    if view["packages"] != expected_pkgs and not (all("ecosystem" not in x for x in req["body"]["packages"]) and view["packages"] == legacy_pkgs): err_validation()
                    if any(not release_by(x["ecosystem"], x["package"], x["version"], reqday) for x in expected_pkgs): err_validation()
                if not any(h["criticality"] == view.get("criticality") and h["windows"] == view.get("windows") for h in dep["history"]): err_validation()
                if route == "change":
                    changes = [h for h in dep["history"] if h["day"] == reqday]
                    if not any(("criticality" not in req["body"] or h["criticality"] == req["body"]["criticality"]) and ("windows" not in req["body"] or h["windows"] == req["body"]["windows"]) and h["criticality"] == view["criticality"] and h["windows"] == view["windows"] for h in changes): err_validation()
        if accepted != day: err_validation()
        replay_import_history(st, records)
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
