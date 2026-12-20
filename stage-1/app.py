#!/usr/bin/env python3
"""Exposure Stage 1 service (Python standard library only)."""
import hashlib
import json
import os
import re
import sqlite3
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

VERSION_RE = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")
PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
BANDS = ((90, 7), (70, 30), (40, 90), (0, 180))


class ApiError(Exception):
    def __init__(self, status, code, message=""):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def is_str(v):
    return isinstance(v, str)


def parse_version(v):
    if not is_str(v):
        raise ApiError(422, "validation_failed", "bad version")
    m = VERSION_RE.fullmatch(v)
    if not m:
        raise ApiError(422, "validation_failed", "bad version")
    return tuple(int(x) for x in m.groups())


def vkey(v):
    return "%012d.%012d.%012d" % parse_version(v)


def fix_by(opened_day, severity):
    return opened_day + next(days for floor, days in BANDS if severity >= floor)


def compiled_ranges(ranges):
    return [(vkey(r["introduced"]) if r["introduced"] is not None else None,
             vkey(r["fixed"]) if r["fixed"] is not None else None) for r in ranges]


def in_ranges(vk, ranges):
    return any((i is None or vk >= i) and (f is None or vk < f) for i, f in ranges)


def check_obj(obj, required, optional=()):
    if not isinstance(obj, dict):
        raise ApiError(422, "validation_failed", "body must be an object")
    keys = set(obj)
    if not set(required) <= keys or not keys <= set(required) | set(optional):
        raise ApiError(422, "validation_failed", "bad fields")


def no_dup_pairs(pairs):
    out = {}
    for k, v in pairs:
        if k in out:
            raise ApiError(422, "validation_failed", "duplicate key")
        out[k] = v
    return out


def check_token(v):
    if not is_str(v) or not v:
        raise ApiError(422, "validation_failed", "bad token")
    return v


def check_windows(w):
    if not isinstance(w, list) or not w or len(w) > 7:
        raise ApiError(422, "validation_failed", "bad windows")
    seen = set()
    for x in w:
        if not is_int(x) or x < 0 or x > 6 or x in seen:
            raise ApiError(422, "validation_failed", "bad windows")
        seen.add(x)
    return list(w)


def validate_reset(body):
    try:
        check_obj(body, ("teams", "deployments", "feed_token", "scanner_token", "ops_token"))
        teams = []
        if not isinstance(body["teams"], list):
            raise ApiError(422, "validation_failed")
        for t in body["teams"]:
            check_obj(t, ("team_id", "token"))
            if not is_str(t["team_id"]) or not ID_RE.fullmatch(t["team_id"]):
                raise ApiError(422, "validation_failed")
            teams.append({"team_id": t["team_id"], "token": check_token(t["token"])})
        deps = []
        if not isinstance(body["deployments"], list):
            raise ApiError(422, "validation_failed")
        for d in body["deployments"]:
            check_obj(d, ("deployment_id", "team_id", "criticality", "windows"))
            if not is_str(d["deployment_id"]) or not ID_RE.fullmatch(d["deployment_id"]):
                raise ApiError(422, "validation_failed")
            if not is_str(d["team_id"]) or not ID_RE.fullmatch(d["team_id"]):
                raise ApiError(422, "validation_failed")
            if not is_int(d["criticality"]) or d["criticality"] < 1 or d["criticality"] > 5:
                raise ApiError(422, "validation_failed")
            deps.append({"deployment_id": d["deployment_id"], "team_id": d["team_id"],
                         "criticality": d["criticality"], "windows": check_windows(d["windows"])})
        tokens = [t["token"] for t in teams] + [check_token(body["feed_token"]),
                                                 check_token(body["scanner_token"]),
                                                 check_token(body["ops_token"])]
        if len(set(tokens)) != len(tokens):
            raise ApiError(422, "validation_failed")
        if len({t["team_id"] for t in teams}) != len(teams):
            raise ApiError(422, "validation_failed")
        if len({d["deployment_id"] for d in deps}) != len(deps):
            raise ApiError(422, "validation_failed")
        tids = {t["team_id"] for t in teams}
        if any(d["team_id"] not in tids for d in deps):
            raise ApiError(422, "validation_failed")
    except ApiError:
        raise
    except Exception:
        raise ApiError(422, "validation_failed")
    return {"teams": teams, "deployments": deps, "feed_token": body["feed_token"],
            "scanner_token": body["scanner_token"], "ops_token": body["ops_token"]}


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tokens (token TEXT PRIMARY KEY, role TEXT NOT NULL, scope TEXT NOT NULL,
    team_id TEXT);
CREATE TABLE IF NOT EXISTS used_tokens (token TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS teams (team_id TEXT PRIMARY KEY, token TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS deployments (deployment_id TEXT PRIMARY KEY, team_id TEXT NOT NULL,
    criticality INTEGER NOT NULL, windows TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS changes (seq INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL, day INTEGER NOT NULL, criticality INTEGER, windows TEXT);
CREATE TABLE IF NOT EXISTS releases (package TEXT NOT NULL, version TEXT NOT NULL,
    vkey TEXT NOT NULL, day INTEGER NOT NULL, PRIMARY KEY (package, version));
CREATE TABLE IF NOT EXISTS advisories (advisory_id TEXT PRIMARY KEY, package TEXT NOT NULL,
    ranges TEXT NOT NULL, severity INTEGER NOT NULL, likelihood INTEGER NOT NULL,
    published_day INTEGER NOT NULL, exploited_day INTEGER);
CREATE TABLE IF NOT EXISTS scans (seq INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL, day INTEGER NOT NULL, packages TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exposures (deployment_id TEXT NOT NULL, advisory_id TEXT NOT NULL,
    package TEXT NOT NULL, version TEXT NOT NULL, opened_day INTEGER NOT NULL,
    fix_by INTEGER NOT NULL, PRIMARY KEY (deployment_id, advisory_id));
CREATE TABLE IF NOT EXISTS plans (day INTEGER PRIMARY KEY, slots INTEGER NOT NULL,
    upgrades TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS idem (caller TEXT NOT NULL, key TEXT NOT NULL, path TEXT NOT NULL,
    body TEXT NOT NULL, status INTEGER NOT NULL, response TEXT, PRIMARY KEY (caller, key));
"""


class IdemTable:
    """Idempotency records, held in memory and duplicated in SQLite for durability."""

    def __init__(self, db):
        self.db = db
        self.map = {}
        for r in db.execute("SELECT * FROM idem"):
            self.map[(r["caller"], r["key"])] = (r["path"], r["body"], r["status"],
                                                 r["response"])

    def get(self, scope, key):
        return self.map.get((scope, key))

    def put(self, scope, key, path, body, status, response):
        self.db.execute(
            "INSERT OR REPLACE INTO idem(caller, key, path, body, status, response) VALUES (?,?,?,?,?,?)",
            (scope, key, path, body, status, response))
        self.map[(scope, key)] = (path, body, status, response)


class State:
    """The whole service state in memory; mirrors the SQLite tables that are the durable copy."""

    def __init__(self, db):
        self.db = db
        self.day = 0
        self.tokens = {}       # token -> dict(role, scope, team_id)
        self.used = set()      # tokens held or held before
        self.teams = {}        # team_id -> current token
        self.deps = {}         # deployment_id -> dict(deployment_id, team_id, criticality, windows)
        self.changes = {}      # deployment_id -> [(day, criticality|None, windows|None)]
        self.releases = {}     # package -> [(vkey, version)] sorted
        self.release_set = set()
        self.advisories = {}   # advisory_id -> advisory dict
        self.adv_by_pkg = {}   # package -> [advisory_id]
        self.adv_ranges = {}   # advisory_id -> compiled ranges
        self.scans = {}        # deployment_id -> (day, {package: version})
        self.exposures = {}    # (deployment_id, advisory_id) -> exposure dict
        self.plans = {}        # day -> plan
        self.idem = IdemTable(db)

    # ---- index maintenance ----

    def add_token(self, token, role, scope, team_id):
        self.used.add(token)
        old_token = None
        for t, info in self.tokens.items():
            if info["role"] == role and info["scope"] == scope:
                old_token = t
                break
        if old_token is not None:
            del self.tokens[old_token]
        self.tokens[token] = {"role": role, "scope": scope, "team_id": team_id}
        self.used.discard(token)
        return old_token

    def config_at(self, dep_id, day):
        dep = self.deps[dep_id]
        crit, wins = dep["criticality"], dep["windows"]
        for d, c, w in self.changes.get(dep_id, ()):
            if d <= day:
                if c is not None:
                    crit = c
                if w is not None:
                    wins = w
        return crit, wins

    def sync_exposures(self, dep_id, running, day):
        """After a scan: running is {package: version} now; align open exposures and return
        the exposure rows to insert/delete in the database."""
        before = {k: v for k, v in self.exposures.items() if k[0] == dep_id}
        wanted = {}
        for pkg, ver in running.items():
            vk = vkey(ver)
            for aid in self.adv_by_pkg.get(pkg, ()):
                if in_ranges(vk, self.adv_ranges[aid]):
                    wanted[aid] = (pkg, ver)
        insert_rows, delete_rows = [], []
        for key, e in before.items():
            aid = key[1]
            if aid not in wanted:
                delete_rows.append(key)
                del self.exposures[key]
        for aid, (pkg, ver) in wanted.items():
            key = (dep_id, aid)
            if key in self.exposures:
                e = self.exposures[key]
                if e["version"] != ver:
                    e["version"] = ver
                    e["package"] = pkg
            else:
                fb = fix_by(day, self.advisories[aid]["severity"])
                self.exposures[key] = {"deployment_id": dep_id, "advisory_id": aid,
                                       "package": pkg, "version": ver, "opened_day": day,
                                       "fix_by": fb}
                insert_rows.append(self.exposures[key])
        return insert_rows, delete_rows

    def sync_advisory(self, adv):
        aid = adv["advisory_id"]
        self.advisories[aid] = adv
        self.adv_ranges[aid] = compiled_ranges(adv["ranges"])
        self.adv_by_pkg.setdefault(adv["package"], []).append(aid)
        insert_rows = []
        for dep_id, (sday, running) in self.scans.items():
            ver = running.get(adv["package"])
            self.adv_ranges[aid] = compiled_ranges(adv["ranges"])
            if ver is None or not in_ranges(vkey(ver), self.adv_ranges[aid]) or (dep_id, aid) in self.exposures:
                continue
            e = {"deployment_id": dep_id, "advisory_id": aid, "package": adv["package"],
                 "version": ver, "opened_day": adv["published_day"],
                 "fix_by": fix_by(adv["published_day"], adv["severity"])}
            self.exposures[(dep_id, aid)] = e
            insert_rows.append(e)
        return insert_rows

    def expose_view(self, e):
        adv = self.advisories[e["advisory_id"]]
        return {"deployment_id": e["deployment_id"], "advisory_id": e["advisory_id"],
                "package": e["package"], "version": e["version"],
                "opened_day": e["opened_day"], "fix_by": e["fix_by"],
                "exploited": adv["exploited_day"] is not None,
                "overdue": self.day > e["fix_by"]}


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        self.s = None
        self.load()

    def load(self):
        db = self.db
        st = State(db)
        row = db.execute("SELECT v FROM meta WHERE k='day'").fetchone()
        st.day = int(row["v"]) if row else 0
        for r in db.execute("SELECT * FROM tokens"):
            st.tokens[r["token"]] = {"role": r["role"], "scope": r["scope"], "team_id": r["team_id"]}
        st.used = {r["token"] for r in db.execute("SELECT token FROM used_tokens")}
        for t in st.tokens:
            st.used.discard(t)
        st.teams = {r["team_id"]: r["token"] for r in db.execute("SELECT * FROM teams")}
        for r in db.execute("SELECT * FROM deployments ORDER BY deployment_id"):
            st.deps[r["deployment_id"]] = {"deployment_id": r["deployment_id"],
                                           "team_id": r["team_id"],
                                           "criticality": r["criticality"],
                                           "windows": json.loads(r["windows"])}
        for r in db.execute("SELECT * FROM changes ORDER BY seq"):
            st.changes.setdefault(r["deployment_id"], []).append(
                (r["day"], r["criticality"],
                 json.loads(r["windows"]) if r["windows"] is not None else None))
        for r in db.execute("SELECT * FROM releases ORDER BY package, vkey"):
            st.releases.setdefault(r["package"], []).append((r["vkey"], r["version"]))
            st.release_set.add((r["package"], r["version"]))
        for r in db.execute("SELECT * FROM advisories ORDER BY rowid"):
            adv = {"advisory_id": r["advisory_id"], "package": r["package"],
                   "ranges": json.loads(r["ranges"]), "severity": r["severity"],
                   "likelihood": r["likelihood"], "published_day": r["published_day"],
                   "exploited_day": r["exploited_day"]}
            st.advisories[adv["advisory_id"]] = adv
            st.adv_by_pkg.setdefault(adv["package"], []).append(adv["advisory_id"])
            st.adv_ranges[adv["advisory_id"]] = compiled_ranges(adv["ranges"])
        for r in db.execute("SELECT deployment_id, day, packages FROM scans ORDER BY seq"):
            st.scans[r["deployment_id"]] = (
                r["day"], {p["package"]: p["version"] for p in json.loads(r["packages"])})
        for r in db.execute("SELECT * FROM exposures"):
            st.exposures[(r["deployment_id"], r["advisory_id"])] = {
                "deployment_id": r["deployment_id"], "advisory_id": r["advisory_id"],
                "package": r["package"], "version": r["version"],
                "opened_day": r["opened_day"], "fix_by": r["fix_by"]}
        for r in db.execute("SELECT * FROM plans"):
            st.plans[r["day"]] = {"day": r["day"], "slots": r["slots"],
                                  "upgrades": json.loads(r["upgrades"])}
        self.s = st

    def rollback(self):
        self.db.execute("ROLLBACK")
        self.load()


def compute_plan(st, day, slots):
    rel, advs, ex, scans = st.releases, st.advisories, st.exposures, st.scans
    cur_day = st.day
    cands = []
    for (dep_id, aid), e in ex.items():
        crit, wins = st.config_at(dep_id, cur_day)
        if day % 7 not in wins:
            continue
        adv = advs[aid]
        sc = scans.get(dep_id)
        if sc is None:
            continue
        running = sc[1].get(e["package"])
        if running is None:
            continue
        running_vk = vkey(running)
        target = None
        ar = st.adv_ranges[aid]
        for vk, ver in rel.get(e["package"], ()):
            if vk > running_vk and not in_ranges(vk, ar):
                target = ver
                break
        if target is None:
            continue
        exploited = adv["exploited_day"] is not None and adv["exploited_day"] <= day
        weight = crit * adv["severity"] * (10 if exploited else 1) * (5 if day > e["fix_by"] else 1)
        cands.append((-weight, dep_id, aid, e["package"], target))
    cands.sort()
    upgrades = []
    done = set()
    for _, dep_id, aid, pkg, target in cands:
        if len(upgrades) >= slots:
            break
        if (dep_id, pkg) in done:
            continue
        done.add((dep_id, pkg))
        upgrades.append({"deployment_id": dep_id, "package": pkg, "version": target})
    upgrades.sort(key=lambda u: (u["deployment_id"], u["package"]))
    return upgrades


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Exposure/1.0"
    disable_nagle_algorithm = True
    store = None

    def log_message(self, fmt, *args):
        pass

    def send_json(self, status, obj):
        data = b"" if obj is None else json.dumps(obj, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def read_body(self):
        te = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in te:
            chunks = []
            while True:
                line = self.rfile.readline().strip()
                size = int(line.split(b";")[0], 16)
                if size == 0:
                    while self.rfile.readline().strip():
                        pass
                    break
                chunks.append(self.rfile.read(size))
                self.rfile.readline()
            return b"".join(chunks)
        length = self.headers.get("Content-Length")
        if length is None:
            return b""
        try:
            n = int(length)
        except ValueError:
            return b""
        return self.rfile.read(n) if n > 0 else b""

    def handle_any(self, method):
        try:
            raw = self.read_body() if method != "GET" else b""
            parts = urlsplit(self.path)
            path = parts.path
            if len(path) > 1 and path.endswith("/"):
                path = path[:-1]
            query = parse_qs(parts.query, keep_blank_values=True)
            status, payload = self.route(method, path, query, raw)
            self.send_json(status, payload)
        except ApiError as e:
            self.send_json(e.status, {"error": {"code": e.code, "message": e.message}})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            traceback.print_exc()
            try:
                self.send_json(500, {"error": {"code": "internal", "message": "internal error"}})
            except Exception:
                pass

    def do_GET(self):
        self.handle_any("GET")

    def do_POST(self):
        self.handle_any("POST")

    def do_PUT(self):
        self.handle_any("PUT")

    def do_DELETE(self):
        self.handle_any("DELETE")

    def do_PATCH(self):
        self.handle_any("PATCH")

    def route(self, method, path, query, raw):
        if path == "/health":
            if method == "GET":
                return 200, {"status": "ok"}
            raise ApiError(404, "not_found")
        if path == "/_test/reset":
            if method != "POST":
                raise ApiError(404, "not_found")
            return self.post_reset(raw)
        if path == "/_test/export":
            if method != "GET":
                raise ApiError(404, "not_found")
            return self.get_export()
        if path == "/_test/import":
            if method != "POST":
                raise ApiError(404, "not_found")
            return self.post_import(raw)

        store = self.store
        with store.lock:
            caller = self.authenticate()
            body = self.parse_body(raw) if method == "POST" else None
            segs = [unquote(s) for s in path.split("/")[1:]] if path != "/" else [""]
            route = None
            params = {}
            if segs == ["tokens"] and method == "POST":
                route = "tokens"
            elif segs == ["releases"] and method == "POST":
                route = "releases"
            elif segs == ["advisories"] and method == "POST":
                route = "advisories"
            elif len(segs) == 2 and segs[0] == "advisories" and method == "GET":
                route, params["advisory_id"] = "advisory_get", segs[1]
            elif len(segs) == 3 and segs[0] == "advisories" and segs[2] == "exploited" and method == "POST":
                route, params["advisory_id"] = "exploited", segs[1]
            elif len(segs) == 3 and segs[0] == "deployments" and segs[2] == "scans" and method == "POST":
                route, params["deployment_id"] = "scans", segs[1]
            elif len(segs) == 3 and segs[0] == "deployments" and segs[2] == "changes" and method == "POST":
                route, params["deployment_id"] = "changes", segs[1]
            elif len(segs) == 2 and segs[0] == "deployments" and method == "GET":
                route, params["deployment_id"] = "deployment_get", segs[1]
            elif segs == ["exposures"] and method == "GET":
                route = "exposures"
            elif segs == ["plans"] and method == "POST":
                route = "plans"
            elif segs == ["summary"] and method == "GET":
                route = "summary"
            if route is None:
                raise ApiError(404, "not_found")

            allowed = {
                "tokens": ("ops",), "releases": ("feed",), "advisories": ("feed",),
                "advisory_get": ("ops",), "exploited": ("feed",), "scans": ("scanner",),
                "changes": ("ops",), "deployment_get": ("team", "ops"),
                "exposures": ("team", "ops"), "plans": ("ops",), "summary": ("ops",),
            }[route]
            if caller["role"] not in allowed:
                raise ApiError(403, "forbidden", "not allowed")
            if "advisory_id" in params:
                aid = params["advisory_id"]
                adv = store.s.advisories.get(aid) if ID_RE.fullmatch(aid) else None
                if adv is None:
                    raise ApiError(404, "not_found", "unknown advisory")
                params["adv"] = adv
            if "deployment_id" in params:
                params["dep"] = self.path_deployment(caller, params["deployment_id"])

            kind = {"tokens": "tokens", "releases": "releases", "advisories": "advisories",
                    "exploited": "day", "scans": "scans", "changes": "changes",
                    "plans": "plans"}.get(route)
            if kind:
                body = self.validate(kind, body)

            if route == "exposures":
                return self.get_exposures(caller, query)
            if route == "summary":
                return self.get_summary()
            if route == "deployment_get":
                return 200, {"deployment": self.deployment_record(params["dep"]["deployment_id"])}
            if route == "advisory_get":
                return 200, {"advisory": dict(params["adv"])}

            key = self.headers.get("Idempotency-Key")
            if key is None or not (1 <= len(key) <= 200):
                raise ApiError(422, "validation_failed", "bad Idempotency-Key")
            canon = json.dumps(body, sort_keys=True, separators=(",", ":")) if body is not None else ""
            scope = caller["scope"]
            prev = store.s.idem.get(scope, key)
            if prev is not None:
                ppath, pbody, pstatus, presp = prev
                if ppath != path or pbody != canon:
                    raise ApiError(409, "idempotency_key_reuse", "key reused")
                if pstatus == 204 and presp is None:
                    return 204, None
                return pstatus, (json.loads(presp) if presp is not None else None)

            if body["day"] < store.s.day:
                raise ApiError(409, "stale_time", "day is stale")

            store.db.execute("BEGIN IMMEDIATE")
            try:
                status, payload = self.dispatch_state(route, caller, params, body)
                text = json.dumps(payload, separators=(",", ":")) if payload is not None else None
                store.s.idem.put(scope, key, path, canon, status, text)
                store.db.execute("COMMIT")
            except Exception:
                store.rollback()
                raise
            return status, (json.loads(text) if text is not None else None)

    # ---- request plumbing ----

    def authenticate(self):
        h = self.headers.get("Authorization")
        if not h or not h.startswith("Bearer "):
            raise ApiError(401, "unauthenticated", "missing token")
        info = self.store.s.tokens.get(h[len("Bearer "):])
        if info is None:
            raise ApiError(401, "unauthenticated", "unknown token")
        return info

    def path_deployment(self, caller, dep_id):
        dep = self.store.s.deps.get(dep_id)
        if dep is None:
            raise ApiError(404, "not_found", "unknown deployment")
        if caller["role"] == "team" and dep["team_id"] != caller["team_id"]:
            raise ApiError(404, "not_found", "unknown deployment")
        return dep

    def parse_body(self, raw):
        if not raw:
            raise ApiError(422, "validation_failed", "missing body")
        try:
            return json.loads(raw.decode("utf-8"), object_pairs_hook=no_dup_pairs)
        except ApiError:
            raise
        except Exception:
            raise ApiError(422, "validation_failed", "malformed json")

    def validate(self, kind, body):
        if kind == "day":
            check_obj(body, ("day",))
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed", "bad day")
            return {"day": body["day"]}
        if kind == "tokens":
            if not isinstance(body, dict):
                raise ApiError(422, "validation_failed")
            keys = set(body)
            if "day" not in keys or not keys <= {"team_id", "day", "role", "feed", "scanner", "token"}:
                raise ApiError(422, "validation_failed")
            roles = [k for k in ("role", "feed", "scanner") if k in keys]
            if "team_id" in keys:
                if "token" not in keys or roles:
                    raise ApiError(422, "validation_failed")
                if not is_str(body["team_id"]) or not ID_RE.fullmatch(body["team_id"]):
                    raise ApiError(422, "validation_failed")
                token = check_token(body["token"])
                role, team_id = "team", body["team_id"]
            else:
                if len(roles) != 1:
                    raise ApiError(422, "validation_failed")
                tok = check_token(body.get("token"))
                if roles[0] == "role":
                    if body["role"] not in ("ops", "feed", "scanner"):
                        raise ApiError(422, "validation_failed")
                    role, team_id, token = body["role"], None, tok
                else:
                    val = body[roles[0]]
                    if not is_str(val) or not val or (tok is not None and val == tok):
                        raise ApiError(422, "validation_failed")
                    role, team_id, token = roles[0], None, val
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            return {"role": role, "team_id": team_id, "token": token, "day": body["day"]}
        if kind == "releases":
            check_obj(body, ("package", "version", "day"))
            if not is_str(body["package"]) or not PACKAGE_RE.fullmatch(body["package"]):
                raise ApiError(422, "validation_failed")
            parse_version(body["version"])
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            return {"package": body["package"], "version": body["version"], "day": body["day"]}
        if kind == "advisories":
            check_obj(body, ("advisory_id", "package", "ranges", "severity", "likelihood", "day"))
            if not is_str(body["advisory_id"]) or not ID_RE.fullmatch(body["advisory_id"]):
                raise ApiError(422, "validation_failed")
            if not is_str(body["package"]) or not PACKAGE_RE.fullmatch(body["package"]):
                raise ApiError(422, "validation_failed")
            ranges = body["ranges"]
            if not isinstance(ranges, list) or not (1 <= len(ranges) <= 10):
                raise ApiError(422, "validation_failed")
            out_ranges = []
            for r in ranges:
                check_obj(r, ("introduced", "fixed"))
                i, f = r["introduced"], r["fixed"]
                if i is not None:
                    parse_version(i)
                if f is not None:
                    parse_version(f)
                if i is not None and f is not None and not vkey(i) < vkey(f):
                    raise ApiError(422, "validation_failed", "introduced not older than fixed")
                out_ranges.append({"introduced": i, "fixed": f})
            if not is_int(body["severity"]) or not (0 <= body["severity"] <= 100):
                raise ApiError(422, "validation_failed")
            if not is_int(body["likelihood"]) or not (0 <= body["likelihood"] <= 1000):
                raise ApiError(422, "validation_failed")
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            return {"advisory_id": body["advisory_id"], "package": body["package"],
                    "ranges": out_ranges, "severity": body["severity"],
                    "likelihood": body["likelihood"], "day": body["day"]}
        if kind == "scans":
            check_obj(body, ("day", "packages"))
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            if not isinstance(body["packages"], list):
                raise ApiError(422, "validation_failed")
            seen = set()
            pkgs = []
            for p in body["packages"]:
                check_obj(p, ("package", "version"))
                if not is_str(p["package"]) or not PACKAGE_RE.fullmatch(p["package"]):
                    raise ApiError(422, "validation_failed")
                parse_version(p["version"])
                if p["package"] in seen:
                    raise ApiError(422, "validation_failed", "duplicate package")
                seen.add(p["package"])
                pkgs.append({"package": p["package"], "version": p["version"]})
            return {"day": body["day"], "packages": pkgs}
        if kind == "changes":
            if not isinstance(body, dict):
                raise ApiError(422, "validation_failed")
            keys = set(body)
            if "day" not in keys or not keys <= {"day", "criticality", "windows"} or not (
                    "criticality" in keys or "windows" in keys):
                raise ApiError(422, "validation_failed")
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            out = {"day": body["day"]}
            if "criticality" in keys:
                c = body["criticality"]
                if not is_int(c) or not (1 <= c <= 5):
                    raise ApiError(422, "validation_failed")
                out["criticality"] = c
            if "windows" in keys:
                out["windows"] = check_windows(body["windows"])
            return out
        if kind == "plans":
            check_obj(body, ("day", "slots"))
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            if not is_int(body["slots"]) or not (0 <= body["slots"] <= 1000):
                raise ApiError(422, "validation_failed")
            return {"day": body["day"], "slots": body["slots"]}
        raise ApiError(422, "validation_failed")

    # ---- state-changing operations (inside the transaction) ----

    def dispatch_state(self, route, caller, params, body):
        if route == "tokens":
            return self.do_tokens(body)
        if route == "releases":
            return self.do_release(body)
        if route == "advisories":
            return self.do_advisory(body)
        if route == "exploited":
            return self.do_exploited(params["adv"], body["day"])
        if route == "scans":
            return self.do_scan(params["dep"], body)
        if route == "changes":
            return self.do_change(params["dep"], body)
        if route == "plans":
            return self.do_plan(body)
        raise ApiError(404, "not_found")

    def do_tokens(self, body):
        store = self.store
        s, db = store.s, store.db
        role, team_id, token, day = body["role"], body["team_id"], body["token"], body["day"]
        if role == "team" and team_id not in s.teams:
            raise ApiError(404, "not_found", "unknown team")
        if token in s.tokens or token in s.used:
            raise ApiError(409, "token_taken", "token taken")
        if role == "team":
            old = s.teams[team_id]
            scope = team_id
        else:
            old = None
            for t, info in s.tokens.items():
                if info["role"] == role and info["scope"] == role:
                    old = t
                    break
            scope = role
        if old is not None:
            db.execute("DELETE FROM tokens WHERE token=?", (old,))
            db.execute("INSERT OR REPLACE INTO used_tokens(token) VALUES (?)", (old,))
            s.tokens.pop(old, None)
            s.used.add(old)
        db.execute("DELETE FROM used_tokens WHERE token=?", (token,))
        db.execute("INSERT INTO tokens(token, role, scope, team_id) VALUES (?,?,?,?)",
                   (token, role, scope, team_id))
        s.add_token(token, role, scope, team_id)
        if role == "team":
            db.execute("UPDATE teams SET token=? WHERE team_id=?", (token, team_id))
            s.teams[team_id] = token
            payload = {"token": {"team_id": team_id, "day": day}}
        else:
            payload = {"token": {"role": role, "day": day}}
        if day > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            s.day = day
        return 200, payload

    def do_release(self, body):
        store = self.store
        s, db = store.s, store.db
        pkg, ver, day = body["package"], body["version"], body["day"]
        if (pkg, ver) in s.release_set:
            raise ApiError(409, "already_released", "already released")
        vk = vkey(ver)
        db.execute("INSERT INTO releases VALUES (?,?,?,?)", (pkg, ver, vk, day))
        pairs = s.releases.setdefault(pkg, [])
        pairs.append((vk, ver))
        pairs.sort()
        s.release_set.add((pkg, ver))
        if day > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            s.day = day
        return 201, {"release": {"package": pkg, "version": ver, "day": day}}

    def do_advisory(self, body):
        store = self.store
        s, db = store.s, store.db
        aid = body["advisory_id"]
        if aid in s.advisories:
            raise ApiError(409, "already_exists", "advisory exists")
        db.execute("INSERT INTO advisories VALUES (?,?,?,?,?,?,NULL)",
                   (aid, body["package"], json.dumps(body["ranges"]), body["severity"],
                    body["likelihood"], body["day"]))
        adv = {"advisory_id": aid, "package": body["package"], "ranges": body["ranges"],
               "severity": body["severity"], "likelihood": body["likelihood"],
               "published_day": body["day"], "exploited_day": None}
        for e in s.sync_advisory(adv):
            db.execute("INSERT INTO exposures VALUES (?,?,?,?,?,?)",
                       (e["deployment_id"], e["advisory_id"], e["package"], e["version"],
                        e["opened_day"], e["fix_by"]))
        if body["day"] > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(body["day"]),))
            s.day = body["day"]
        return 201, {"advisory": dict(adv)}

    def do_exploited(self, adv, day):
        store = self.store
        s, db = store.s, store.db
        if adv["exploited_day"] is not None:
            raise ApiError(409, "already_exploited", "already exploited")
        db.execute("UPDATE advisories SET exploited_day=? WHERE advisory_id=?",
                   (day, adv["advisory_id"]))
        adv["exploited_day"] = day
        if day > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            s.day = day
        return 200, {"advisory": dict(adv)}

    def do_scan(self, dep, body):
        store = self.store
        s, db = store.s, store.db
        for p in body["packages"]:
            if (p["package"], p["version"]) not in s.release_set:
                raise ApiError(409, "unknown_release", "unknown release")
        dep_id, day = dep["deployment_id"], body["day"]
        pkgs = sorted(body["packages"], key=lambda p: p["package"])
        db.execute("INSERT INTO scans(deployment_id, day, packages) VALUES (?,?,?)",
                   (dep_id, day, json.dumps(pkgs)))
        running = {p["package"]: p["version"] for p in pkgs}
        ins, dels = s.sync_exposures(dep_id, running, day)
        for key in dels:
            db.execute("DELETE FROM exposures WHERE deployment_id=? AND advisory_id=?", key)
        for e in ins:
            db.execute("INSERT INTO exposures VALUES (?,?,?,?,?,?)",
                       (e["deployment_id"], e["advisory_id"], e["package"], e["version"],
                        e["opened_day"], e["fix_by"]))
        s.scans[dep_id] = (day, running)
        if day > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            s.day = day
        return 200, {"deployment": self.deployment_record(dep_id)}

    def do_change(self, dep, body):
        store = self.store
        s, db = store.s, store.db
        dep_id, day = dep["deployment_id"], body["day"]
        crit, wins = body.get("criticality"), body.get("windows")
        db.execute(
            "INSERT INTO changes(deployment_id, day, criticality, windows) VALUES (?,?,?,?)",
            (dep_id, day, crit, json.dumps(wins) if wins is not None else None))
        s.changes.setdefault(dep_id, []).append((day, crit, wins))
        if day > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            s.day = day
        return 200, {"deployment": self.deployment_record(dep_id, at_day=day)}

    def do_plan(self, body):
        store = self.store
        s, db = store.s, store.db
        day, slots = body["day"], body["slots"]
        if day in s.plans:
            raise ApiError(409, "already_planned", "already planned")
        upgrades = compute_plan(s, day, slots)
        db.execute("INSERT INTO plans VALUES (?,?,?)", (day, slots, json.dumps(upgrades)))
        s.plans[day] = {"day": day, "slots": slots, "upgrades": upgrades}
        if day > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            s.day = day
        return 201, {"plan": {"day": day, "slots": slots, "upgrades": upgrades}}

    def deployment_record(self, dep_id, at_day=None):
        s = self.store.s
        dep = s.deps[dep_id]
        crit, wins = s.config_at(dep_id, s.day if at_day is None else at_day)
        st = s.scans.get(dep_id)
        pkgs = [{"package": p, "version": v} for p, v in sorted(st[1].items())] if st else []
        return {"deployment_id": dep_id, "team_id": dep["team_id"], "criticality": crit,
                "windows": list(wins), "packages": pkgs,
                "last_scan_day": st[0] if st else None}

    def get_exposures(self, caller, query):
        s = self.store.s
        for k in query:
            if k not in ("deployment_id", "limit", "after"):
                raise ApiError(422, "validation_failed", "unknown query parameter")
        dep_filter = None
        if "deployment_id" in query:
            vals = query["deployment_id"]
            if len(vals) != 1:
                raise ApiError(422, "validation_failed")
            dep_filter = vals[0]
            if not ID_RE.fullmatch(dep_filter):
                raise ApiError(404, "not_found", "unknown deployment")
            self.path_deployment(caller, dep_filter)
        limit = 100
        if "limit" in query:
            vals = query["limit"]
            if len(vals) != 1 or not re.fullmatch(r"-?[0-9]+", vals[0]):
                raise ApiError(422, "validation_failed", "bad limit")
            limit = int(vals[0])
            if not (1 <= limit <= 500):
                raise ApiError(422, "validation_failed", "bad limit")
        after = None
        if "after" in query:
            vals = query["after"]
            if len(vals) != 1:
                raise ApiError(422, "validation_failed")
            parts = vals[0].split("/")
            if len(parts) != 2 or not ID_RE.fullmatch(parts[0]) or not ID_RE.fullmatch(parts[1]):
                raise ApiError(422, "validation_failed", "bad after")
            after = (parts[0], parts[1])
        deps = s.deps
        rows = []
        for (dep_id, aid), e in s.exposures.items():
            if caller["role"] == "team" and deps[dep_id]["team_id"] != caller["team_id"]:
                continue
            if dep_filter is not None and dep_id != dep_filter:
                continue
            if after is not None and (dep_id, aid) <= after:
                continue
            rows.append(e)
        rows.sort(key=lambda e: (e["deployment_id"], e["advisory_id"]))
        has_more = len(rows) > limit
        return 200, {"exposures": [s.expose_view(e) for e in rows[:limit]], "has_more": has_more}

    def get_summary(self):
        s = self.store.s
        day = s.day
        advs = s.advisories
        open_count = overdue = exploited_open = risk = 0
        for e in s.exposures.values():
            adv = advs[e["advisory_id"]]
            crit, _ = s.config_at(e["deployment_id"], day)
            expl_now = adv["exploited_day"] is not None and adv["exploited_day"] <= day
            late = day > e["fix_by"]
            open_count += 1
            overdue += 1 if late else 0
            exploited_open += 1 if adv["exploited_day"] is not None else 0
            risk += crit * adv["severity"] * (10 if expl_now else 1) * (5 if late else 1)
        return 200, {"day": day, "open_exposures": open_count, "overdue": overdue,
                     "exploited_open": exploited_open, "risk": risk}

    def post_reset(self, raw):
        try:
            body = json.loads(raw.decode("utf-8"), object_pairs_hook=no_dup_pairs) if raw else None
        except Exception:
            raise ApiError(422, "validation_failed", "bad json")
        doc = validate_reset(body)
        store = self.store
        with store.lock:
            db = store.db
            db.execute("BEGIN IMMEDIATE")
            try:
                for t in ("tokens", "used_tokens", "teams", "deployments", "changes", "releases",
                          "advisories", "scans", "exposures", "plans", "idem", "meta",
                          "sqlite_sequence"):
                    db.execute("DELETE FROM " + t)
                for t in doc["teams"]:
                    db.execute("INSERT INTO teams VALUES (?,?)", (t["team_id"], t["token"]))
                    db.execute("INSERT INTO tokens VALUES (?,?,?,?)",
                               (t["token"], "team", t["team_id"], t["team_id"]))
                for role, tok in (("feed", doc["feed_token"]), ("scanner", doc["scanner_token"]),
                                  ("ops", doc["ops_token"])):
                    db.execute("INSERT INTO tokens VALUES (?,?,?,?)", (tok, role, role, None))
                for d in doc["deployments"]:
                    db.execute("INSERT INTO deployments VALUES (?,?,?,?)",
                               (d["deployment_id"], d["team_id"], d["criticality"],
                                json.dumps(d["windows"])))
                db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', '0')")
                db.execute("COMMIT")
            except Exception:
                db.execute("ROLLBACK")
                raise
            store.load()
        return 204, None

    def get_export(self):
        store = self.store
        doc = {"format": "exposure-export", "version": 1}
        tables = ("meta", "tokens", "used_tokens", "teams", "deployments", "changes", "releases",
                  "advisories", "scans", "exposures", "plans", "idem", "sqlite_sequence")
        with store.lock:
            for t in tables:
                doc[t] = [dict(r) for r in store.db.execute("SELECT * FROM " + t)]
        canonical = json.dumps(doc, sort_keys=True, separators=(",", ":"))
        doc["checksum"] = hashlib.sha256(canonical.encode()).hexdigest()
        return 200, doc

    def post_import(self, raw):
        store = self.store
        try:
            doc = json.loads(raw.decode("utf-8"), object_pairs_hook=no_dup_pairs) if raw else None
        except Exception:
            raise ApiError(422, "validation_failed", "bad document")
        tables = ("meta", "tokens", "used_tokens", "teams", "deployments", "changes", "releases",
                  "advisories", "scans", "exposures", "plans", "idem", "sqlite_sequence")
        if not isinstance(doc, dict) or doc.get("format") != "exposure-export" or \
                doc.get("version") != 1 or \
                set(doc) != set(tables) | {"format", "version", "checksum"}:
            raise ApiError(422, "validation_failed", "not an export")
        try:
            checksum = doc.get("checksum")
            body = {k: v for k, v in doc.items() if k != "checksum"}
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
            if not isinstance(checksum, str) or \
                    hashlib.sha256(canonical.encode()).hexdigest() != checksum:
                raise ApiError(422, "validation_failed", "checksum mismatch")
            columns = {
                "meta": ("k", "v"), "tokens": ("token", "role", "scope", "team_id"),
                "used_tokens": ("token",), "teams": ("team_id", "token"),
                "deployments": ("deployment_id", "team_id", "criticality", "windows"),
                "changes": ("seq", "deployment_id", "day", "criticality", "windows"),
                "releases": ("package", "version", "vkey", "day"),
                "advisories": ("advisory_id", "package", "ranges", "severity", "likelihood",
                               "published_day", "exploited_day"),
                "scans": ("seq", "deployment_id", "day", "packages"),
                "exposures": ("deployment_id", "advisory_id", "package", "version", "opened_day",
                              "fix_by"),
                "plans": ("day", "slots", "upgrades"),
                "idem": ("caller", "key", "path", "body", "status", "response"),
                "sqlite_sequence": ("name", "seq"),
            }
            for t, cols in columns.items():
                if not isinstance(doc[t], list):
                    raise ApiError(422, "validation_failed", "bad table")
                for r in doc[t]:
                    if not isinstance(r, dict) or set(r) != set(cols):
                        raise ApiError(422, "validation_failed", "bad row")
                    if not all(isinstance(r[c], (str, int, type(None))) for c in cols):
                        raise ApiError(422, "validation_failed", "bad value")
            with store.lock:
                db = store.db
                db.execute("BEGIN IMMEDIATE")
                try:
                    for t in tables[:-1]:
                        db.execute("DELETE FROM " + t)
                    for t, cols in columns.items():
                        ph = ",".join("?" for _ in cols)
                        sql = "INSERT INTO %s(%s) VALUES (%s)" % (t, ",".join(cols), ph)
                        for r in doc[t]:
                            db.execute(sql, tuple(r[c] for c in cols))
                    db.execute("COMMIT")
                except Exception:
                    db.execute("ROLLBACK")
                    raise
                store.load()
        except ApiError:
            raise
        except Exception:
            raise ApiError(422, "validation_failed", "bad export")
        return 204, None


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256


def main():
    port = int(os.environ.get("PORT", "8080"))
    data_dir = os.environ.get("DATA_DIR", "/tmp/exposure-data")
    os.makedirs(data_dir, exist_ok=True)
    Handler.store = Store(os.path.join(data_dir, "exposure.db"))
    httpd = Server(("0.0.0.0", port), Handler)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
