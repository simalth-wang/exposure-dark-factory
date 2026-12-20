#!/usr/bin/env python3
"""Exposure Stage 2 service (Python standard library only)."""
import hashlib
import json
import os
import re
import sqlite3
import threading
import traceback
from functools import cmp_to_key
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlsplit

PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
ECOSYSTEMS = ("plain", "wren", "heron", "crane")
BANDS = ((90, 7), (70, 30), (40, 90), (0, 180))
DAY_RE = re.compile(r"(0|[1-9][0-9]*)")
NUM_RE = r"(?:0|[1-9][0-9]{0,8})"

PLAIN_RE = re.compile(r"(%s)\.(%s)\.(%s)" % (NUM_RE, NUM_RE, NUM_RE))
WREN_RE = re.compile(
    r"(%s)\.(%s)\.(%s)(?:-([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+([0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?"
    % (NUM_RE, NUM_RE, NUM_RE))
HERON_RE = re.compile(
    r"(?:(\d+)!)?(\d+(?:\.\d+){0,4})(?:(a|b|rc|\.post|\.dev)(\d+))?")
CRANE_RE = re.compile(
    r"(?:(\d+):)?([0-9A-Za-z.+~]+)(?:-([0-9A-Za-z.+~]+))?")
DIGIT_RUN_RE = re.compile(r"\d+")

DUMMY = ("plain", (0, 0, 0))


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


# ---------------------------------------------------------------- ecosystems


def parse_ecosystem(v):
    if v is None:
        return "plain"
    if not is_str(v) or v not in ECOSYSTEMS:
        raise ApiError(422, "validation_failed", "bad ecosystem")
    return v


def ecosystem_of(raw, required=False):
    if raw is None:
        return None
    if not is_str(raw) or raw not in ECOSYSTEMS:
        raise ApiError(422, "validation_failed", "bad ecosystem")
    return raw


# ---------------------------------------------------------------- versions


def _parse_number(s):
    if len(s) > 9 or (len(s) > 1 and s[0] == "0"):
        return None
    return int(s)


def _wren_parse(v):
    m = WREN_RE.fullmatch(v)
    if not m:
        return None
    pre = None
    if m.group(4) is not None:
        pre = []
        for ident in m.group(4).split("."):
            if ident.isdigit():
                n = _parse_number(ident)
                if n is None:
                    return None
                pre.append((1, n))
            else:
                pre.append((0, ident))
    return {"core": (int(m.group(1)), int(m.group(2)), int(m.group(3))), "pre": pre}


def _cmp_wren(a, b):
    if a["core"] != b["core"]:
        return -1 if a["core"] < b["core"] else 1
    pa, pb = a["pre"], b["pre"]
    if pa is None and pb is None:
        return 0
    if pa is None:
        return 1
    if pb is None:
        return -1
    for x, y in zip(pa, pb):
        # numeric identifiers (kind 1) are newer than alphanumeric ones (kind 0)
        if x[0] != y[0]:
            return -1 if x[0] < y[0] else 1
        if x[1] != y[1]:
            return -1 if x[1] < y[1] else 1
    if len(pa) != len(pb):
        return -1 if len(pa) < len(pb) else 1
    return 0


def _heron_parse(v):
    m = HERON_RE.fullmatch(v)
    if not m:
        return None
    epoch = 0
    if m.group(1) is not None:
        epoch = _parse_number(m.group(1))
        if epoch is None:
            return None
    rel = tuple(int(x) for x in m.group(2).split("."))
    suf = None
    if m.group(3) is not None:
        kind = {"a": 1, "b": 2, "rc": 3, ".post": 5, ".dev": 0}[m.group(3)]
        n = _parse_number(m.group(4))
        if n is None:
            return None
        suf = (kind, n)
    return {"epoch": epoch, "rel": rel, "suf": suf}


def _cmp_heron(a, b):
    if a["epoch"] != b["epoch"]:
        return -1 if a["epoch"] < b["epoch"] else 1
    ra = a["rel"] + (0,) * (5 - len(a["rel"]))
    rb = b["rel"] + (0,) * (5 - len(b["rel"]))
    if ra != rb:
        return -1 if ra < rb else 1
    sa = a["suf"] if a["suf"] is not None else (4, 0)
    sb = b["suf"] if b["suf"] is not None else (4, 0)
    if sa != sb:
        return -1 if sa < sb else 1
    return 0


def _crane_split(s):
    non, dig = [], []
    i = 0
    n = len(s)
    while i < n:
        a = i
        while i < n and not s[i].isdigit():
            i += 1
        non.append(s[a:i])
        b = i
        while i < n and s[i].isdigit():
            i += 1
        dig.append(s[b:i] if i > b else None)
    return non, dig


def _crane_parse(v):
    m = CRANE_RE.fullmatch(v)
    if not m:
        return None
    epoch = 0
    if m.group(1) is not None:
        epoch = _parse_number(m.group(1))
        if epoch is None:
            return None
    up, rev = m.group(2), m.group(3)
    if not up[0].isdigit():
        return None
    for run in DIGIT_RUN_RE.findall(up) + (DIGIT_RUN_RE.findall(rev) if rev else []):
        if len(run) > 9:
            return None
    rn, rdd = _crane_split(rev) if rev else ([], [])
    return {"epoch": epoch, "up": up, "rev": rev, "up_parts": _crane_split(up),
            "rev_parts": (rn, rdd) if rev else ([], [])}


_NONDIGIT_RANK = {"~": -2, "": -1, "+": 2, ".": 1}


def _cmp_crane_part(pa, pb):
    na, da = pa
    nb, db = pb
    for i in range(max(len(na), len(nb))):
        a = na[i] if i < len(na) else ""
        b = nb[i] if i < len(nb) else ""
        if a != b:
            c = _cmp_crane_chars(a, b)
            if c:
                return c
        if i < len(da) or i < len(db):
            x = int(da[i]) if i < len(da) and da[i] else 0
            y = int(db[i]) if i < len(db) and db[i] else 0
            if x != y:
                return -1 if x < y else 1
    return 0


def _cmp_crane_chars(a, b):
    """Compare two non-digit runs character by character; '~' is older than the end of the
    run, which is older than any letter; letters are older than '.', which is older than '+'.
    Letters compare as strings."""
    i = 0
    while True:
        ca = a[i] if i < len(a) else ""
        cb = b[i] if i < len(b) else ""
        if ca == cb:
            if ca == "":
                return 0
            i += 1
            continue
        return -1 if _crane_char_rank(a, i, ca) < _crane_char_rank(b, i, cb) else 1


def _crane_char_rank(run, i, ch):
    if ch == "":
        return (1, "")
    if ch == "~":
        return (0, "")
    if ch == "+":
        return (4, "")
    if ch == ".":
        return (3, "")
    return (2, run[i:])


def _cmp_crane(a, b):
    if a["epoch"] != b["epoch"]:
        return -1 if a["epoch"] < b["epoch"] else 1
    c = _cmp_crane_part(a["up_parts"], b["up_parts"])
    if c:
        return c
    if a["rev"] is None and b["rev"] is None:
        return 0
    ra = a["rev_parts"] if a["rev"] is not None else ([""], [None])
    rb = b["rev_parts"] if b["rev"] is not None else ([""], [None])
    return _cmp_crane_part(ra, rb)


class Version:
    """A parsed version: ecosystem plus its canonical comparison key. Hashable and
    comparable within one ecosystem via cmp_versions."""

    __slots__ = ("eco", "key", "_hash")

    def __init__(self, eco, key):
        self.eco = eco
        self.key = key
        self._hash = hash((eco, _freeze(key)))

    def __hash__(self):
        return self._hash

    def __eq__(self, other):
        return isinstance(other, Version) and cmp_versions(self, other) == 0

    def __repr__(self):
        return "Version(%r, %r)" % (self.eco, self.key)


def _freeze(k):
    if isinstance(k, dict):
        return tuple((kk, _freeze(vv)) for kk, vv in sorted(k.items()))
    if isinstance(k, (list, tuple)):
        return tuple(_freeze(x) for x in k)
    return k


def parse_version(v, eco="plain"):
    if not is_str(v) or len(v) > 64:
        raise ApiError(422, "validation_failed", "bad version")
    if eco == "plain":
        m = PLAIN_RE.fullmatch(v)
        if not m:
            raise ApiError(422, "validation_failed", "bad version")
        return Version(eco, (int(m.group(1)), int(m.group(2)), int(m.group(3))))
    if eco == "wren":
        p = _wren_parse(v)
    elif eco == "heron":
        p = _heron_parse(v)
    elif eco == "crane":
        p = _crane_parse(v)
    else:
        raise ApiError(422, "validation_failed", "bad ecosystem")
    if p is None:
        raise ApiError(422, "validation_failed", "bad version")
    return Version(eco, p)


def cmp_versions(a, b):
    """Compare two canonical versions (same ecosystem expected)."""
    if a.eco != b.eco:
        return -1 if a.eco < b.eco else 1
    eco = a.eco
    ka, kb = a.key, b.key
    if eco == "plain":
        if ka != kb:
            return -1 if ka < kb else 1
        return 0
    if eco == "wren":
        return _cmp_wren(ka, kb)
    if eco == "heron":
        return _cmp_heron(ka, kb)
    return _cmp_crane(ka, kb)


_VCMP_KEY = cmp_to_key(cmp_versions)


def ver_same(a, b):
    return cmp_versions(a, b) == 0


def ver_lt(a, b):
    return cmp_versions(a, b) < 0


def ver_gt(a, b):
    return cmp_versions(a, b) > 0


def compiled_ranges(ranges, eco):
    out = []
    for r in ranges:
        i = parse_version(r["introduced"], eco) if r["introduced"] is not None else None
        f = parse_version(r["fixed"], eco) if r["fixed"] is not None else None
        out.append((i, f))
    return out


def in_ranges(v, ranges):
    for i, f in ranges:
        if i is not None and ver_lt(v, i):
            continue
        if f is not None and not ver_lt(v, f):
            continue
        return True
    return False


def fix_by(opened_day, severity):
    return opened_day + next(days for floor, days in BANDS if severity >= floor)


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


def pkg_display(rec):
    return "%s %s" % (rec["ecosystem"], rec["package"])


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
CREATE TABLE IF NOT EXISTS releases (ecosystem TEXT NOT NULL, package TEXT NOT NULL,
    version TEXT NOT NULL, day INTEGER NOT NULL, PRIMARY KEY (ecosystem, package, version));
CREATE TABLE IF NOT EXISTS yanks (ecosystem TEXT NOT NULL, package TEXT NOT NULL,
    version TEXT NOT NULL, day INTEGER NOT NULL, PRIMARY KEY (ecosystem, package, version));
CREATE TABLE IF NOT EXISTS advisories (advisory_id TEXT PRIMARY KEY, ecosystem TEXT NOT NULL,
    package TEXT NOT NULL, ranges TEXT NOT NULL, severity INTEGER NOT NULL,
    likelihood INTEGER NOT NULL, published_day INTEGER NOT NULL, exploited_day INTEGER);
CREATE TABLE IF NOT EXISTS scans (seq INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL, day INTEGER NOT NULL, packages TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exposures (deployment_id TEXT NOT NULL, advisory_id TEXT NOT NULL,
    package TEXT NOT NULL, ecosystem TEXT NOT NULL, version TEXT NOT NULL,
    opened_day INTEGER NOT NULL, fix_by INTEGER NOT NULL,
    PRIMARY KEY (deployment_id, advisory_id));
CREATE TABLE IF NOT EXISTS plans (day INTEGER PRIMARY KEY, slots INTEGER NOT NULL,
    upgrades TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS freezes (id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL, from_day INTEGER NOT NULL, until_day INTEGER NOT NULL,
    day INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS idem (caller TEXT NOT NULL, key TEXT NOT NULL, path TEXT NOT NULL,
    body TEXT NOT NULL, status INTEGER NOT NULL, response TEXT, PRIMARY KEY (caller, key));
"""

# Tables copied by export/import, in an order safe for foreign-key-free inserts.
TABLES = ("meta", "tokens", "used_tokens", "teams", "deployments", "changes", "releases",
          "yanks", "advisories", "scans", "exposures", "plans", "freezes", "idem",
          "sqlite_sequence")
COLUMNS = {
    "meta": ("k", "v"), "tokens": ("token", "role", "scope", "team_id"),
    "used_tokens": ("token",), "teams": ("team_id", "token"),
    "deployments": ("deployment_id", "team_id", "criticality", "windows"),
    "changes": ("seq", "deployment_id", "day", "criticality", "windows"),
    "releases": ("ecosystem", "package", "version", "day"),
    "yanks": ("ecosystem", "package", "version", "day"),
    "advisories": ("advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood",
                   "published_day", "exploited_day"),
    "scans": ("seq", "deployment_id", "day", "packages"),
    "exposures": ("deployment_id", "advisory_id", "package", "ecosystem", "version",
                  "opened_day", "fix_by"),
    "plans": ("day", "slots", "upgrades"),
    "freezes": ("id", "deployment_id", "from_day", "until_day", "day"),
    "idem": ("caller", "key", "path", "body", "status", "response"),
    "sqlite_sequence": ("name", "seq"),
}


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
        self.releases = {}     # (ecosystem, package) -> [(canon, version_text)] sorted
        self.release_set = {}  # (ecosystem, package) -> [canon]  (same version, any text)
        self.yanks = {}        # (ecosystem, package) -> set(canon)
        self.advisories = {}   # advisory_id -> advisory dict
        self.adv_by_pkg = {}   # (ecosystem, package) -> [advisory_id]
        self.adv_ranges = {}   # advisory_id -> compiled ranges
        self.scans = {}        # deployment_id -> (day, {(eco, package): version text})
        self.exposures = {}    # (deployment_id, advisory_id) -> exposure dict
        self.plans = {}        # day -> plan
        self.freezes = {}      # deployment_id -> [(from_day, until_day)]
        self.idem = IdemTable(db)

    # ---- index maintenance ----

    def add_token(self, token, role, scope, team_id):
        self.used.add(token)
        old_token = None
        for t, info in list(self.tokens.items()):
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

    def is_frozen(self, dep_id, day):
        return any(f <= day <= u for f, u in self.freezes.get(dep_id, ()))

    def sync_exposures(self, dep_id, running, day):
        """After a scan: running is {(eco, package): version text}; align open exposures and
        return the exposure rows to insert/delete in the database."""
        before = {k: v for k, v in self.exposures.items() if k[0] == dep_id}
        wanted = {}
        for key, ver in running.items():
            canon = parse_version(ver, key[0])
            for aid in self.adv_by_pkg.get(key, ()):
                if in_ranges(canon, self.adv_ranges[aid]):
                    wanted[aid] = (key[0], key[1], ver)
        insert_rows, delete_rows = [], []
        for ekey, e in before.items():
            aid = ekey[1]
            if aid not in wanted:
                delete_rows.append(ekey)
                del self.exposures[ekey]
        for aid, (eco, pkg, ver) in wanted.items():
            ekey = (dep_id, aid)
            if ekey in self.exposures:
                e = self.exposures[ekey]
                if e["version"] != ver:
                    e["version"] = ver
                    e["package"] = pkg
                    e["ecosystem"] = eco
            else:
                fb = fix_by(day, self.advisories[aid]["severity"])
                self.exposures[ekey] = {"deployment_id": dep_id, "advisory_id": aid,
                                        "package": pkg, "ecosystem": eco, "version": ver,
                                        "opened_day": day, "fix_by": fb}
                insert_rows.append(self.exposures[ekey])
        return insert_rows, delete_rows

    def sync_advisory(self, adv):
        aid = adv["advisory_id"]
        key = (adv["ecosystem"], adv["package"])
        self.advisories[aid] = adv
        self.adv_ranges[aid] = compiled_ranges(adv["ranges"], adv["ecosystem"])
        self.adv_by_pkg.setdefault(key, []).append(aid)
        insert_rows = []
        for dep_id, (sday, running) in self.scans.items():
            ver = running.get(key)
            if ver is None or not in_ranges(parse_version(ver, adv["ecosystem"]),
                                            self.adv_ranges[aid]):
                continue
            if (dep_id, aid) in self.exposures:
                continue
            e = {"deployment_id": dep_id, "advisory_id": aid, "package": adv["package"],
                 "ecosystem": adv["ecosystem"], "version": ver,
                 "opened_day": adv["published_day"],
                 "fix_by": fix_by(adv["published_day"], adv["severity"])}
            self.exposures[(dep_id, aid)] = e
            insert_rows.append(e)
        return insert_rows

    def expose_view(self, e):
        adv = self.advisories[e["advisory_id"]]
        return {"deployment_id": e["deployment_id"], "advisory_id": e["advisory_id"],
                "ecosystem": e["ecosystem"], "package": e["package"], "version": e["version"],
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
        for r in db.execute("SELECT ecosystem AS eco, package, version FROM releases ORDER BY rowid"):
            key = (r["eco"], r["package"])
            canon = parse_version(r["version"], r["eco"])
            st.releases.setdefault(key, []).append((canon, r["version"]))
            st.release_set.setdefault(key, []).append(canon)
        for key in st.releases:
            st.releases[key].sort(key=lambda pair: _VCMP_KEY(pair[0]))
        for r in db.execute("SELECT * FROM yanks"):
            st.yanks.setdefault((r["ecosystem"], r["package"]), set()).add(
                parse_version(r["version"], r["ecosystem"]))
        for r in db.execute("SELECT * FROM advisories ORDER BY rowid"):
            adv = {"advisory_id": r["advisory_id"], "ecosystem": r["ecosystem"],
                   "package": r["package"], "ranges": json.loads(r["ranges"]),
                   "severity": r["severity"], "likelihood": r["likelihood"],
                   "published_day": r["published_day"], "exploited_day": r["exploited_day"]}
            st.advisories[adv["advisory_id"]] = adv
            st.adv_by_pkg.setdefault((adv["ecosystem"], adv["package"]), []).append(
                adv["advisory_id"])
            st.adv_ranges[adv["advisory_id"]] = compiled_ranges(adv["ranges"], adv["ecosystem"])
        for r in db.execute("SELECT deployment_id, day, packages FROM scans ORDER BY seq"):
            st.scans[r["deployment_id"]] = (
                r["day"], {(p["ecosystem"], p["package"]): p["version"]
                           for p in json.loads(r["packages"])})
        for r in db.execute("SELECT * FROM exposures"):
            st.exposures[(r["deployment_id"], r["advisory_id"])] = {
                "deployment_id": r["deployment_id"], "advisory_id": r["advisory_id"],
                "package": r["package"], "ecosystem": r["ecosystem"], "version": r["version"],
                "opened_day": r["opened_day"], "fix_by": r["fix_by"]}
        for r in db.execute("SELECT * FROM plans"):
            st.plans[r["day"]] = {"day": r["day"], "slots": r["slots"],
                                  "upgrades": json.loads(r["upgrades"])}
        for r in db.execute("SELECT * FROM freezes ORDER BY id"):
            st.freezes.setdefault(r["deployment_id"], []).append((r["from_day"], r["until_day"]))
        self.s = st

    def rollback(self):
        self.db.execute("ROLLBACK")
        self.load()


def compute_plan(st, day, slots):
    ex, scans = st.exposures, st.scans
    cur_day = st.day
    cands = []
    for (dep_id, aid), e in ex.items():
        crit, wins = st.config_at(dep_id, cur_day)
        if day % 7 not in wins:
            continue
        if st.is_frozen(dep_id, day):
            continue
        adv = st.advisories[aid]
        sc = scans.get(dep_id)
        if sc is None:
            continue
        key = (adv["ecosystem"], adv["package"])
        running = sc[1].get(key)
        if running is None:
            continue
        running_v = parse_version(running, adv["ecosystem"])
        ar = st.adv_ranges[aid]
        yanked = st.yanks.get(key, ())
        target = None
        target_c = None
        for canon, ver in st.releases.get(key, ()):
            if ver_gt(canon, running_v) and not in_ranges(canon, ar) and canon not in yanked:
                target, target_c = ver, canon
                break
        if target is None:
            continue
        exploited = adv["exploited_day"] is not None and adv["exploited_day"] <= day
        weight = crit * adv["severity"] * (10 if exploited else 1) * (5 if day > e["fix_by"] else 1)
        cands.append((-weight, dep_id, aid, adv["ecosystem"], adv["package"], target, target_c))
    cands.sort(key=lambda c: (c[0], c[1], c[2]))
    upgrades = []
    used_slots = 0
    done = set()
    slot_taken = set()
    for _, dep_id, aid, eco, pkg, target, target_c in cands:
        if (dep_id, eco, pkg) in done:
            continue
        slot = None if eco == "plain" else (eco, pkg, target_c)
        if slot is not None and slot in slot_taken:
            done.add((dep_id, eco, pkg))
            upgrades.append({"deployment_id": dep_id, "ecosystem": eco, "package": pkg,
                             "version": target})
            continue
        if used_slots >= slots:
            break
        done.add((dep_id, eco, pkg))
        if slot is not None:
            slot_taken.add(slot)
        used_slots += 1
        upgrades.append({"deployment_id": dep_id, "ecosystem": eco, "package": pkg,
                         "version": target})
    upgrades.sort(key=lambda u: (u["deployment_id"], u["ecosystem"], u["package"]))
    return upgrades


DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Exposure dashboard</title>
<style>
  body { font-family: system-ui, sans-serif; margin: 24px; color: #1f2328; background: #fff; }
  h1 { font-size: 20px; margin: 0 0 16px; }
  .bar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 16px; }
  label { font-size: 13px; margin-right: 4px; }
  input, select, button { font: inherit; padding: 6px 8px; }
  button { cursor: pointer; background: #0969da; color: #fff; border: 0; border-radius: 4px; }
  button.secondary { background: #57606a; }
  .error { color: #cf222e; margin-bottom: 12px; font-weight: 600; }
  .cards { display: flex; flex-wrap: wrap; gap: 12px; margin-bottom: 20px; }
  .card { border: 1px solid #d0d7de; border-radius: 6px; padding: 10px 14px; min-width: 130px; }
  .card .k { font-size: 12px; color: #57606a; }
  .card .v { font-size: 22px; font-weight: 600; }
  table { border-collapse: collapse; width: 100%; font-size: 14px; }
  th, td { text-align: left; padding: 6px 8px; border-bottom: 1px solid #d0d7de; }
  th { background: #f6f8fa; }
  .state-exploited { color: #cf222e; font-weight: 600; }
  .state-overdue { color: #9a6700; font-weight: 600; }
  .state-open { color: #1a7f37; }
  .hidden { display: none !important; }
</style>
</head>
<body>
<h1>Exposure dashboard</h1>
<div class="bar">
  <label for="dashboard-token">Ops token</label>
  <input id="dashboard-token" data-testid="dashboard-token" type="password" autocomplete="off" placeholder="ops token">
  <button data-testid="dashboard-open" type="button">Open</button>
  <button data-testid="dashboard-refresh" type="button" class="secondary">Refresh</button>
  <label for="exposures-ecosystem">Ecosystem</label>
  <select id="exposures-ecosystem" data-testid="exposures-ecosystem" disabled>
    <option value="">all ecosystems</option>
    <option value="plain">plain</option>
    <option value="wren">wren</option>
    <option value="heron">heron</option>
    <option value="crane">crane</option>
  </select>
</div>
<div id="dashboard-error" data-testid="dashboard-error" class="error" role="alert" hidden></div>
<div id="dashboard-content" class="hidden">
  <div class="cards">
    <div class="card"><div class="k">day</div><div class="v" data-testid="summary-day"></div></div>
    <div class="card"><div class="k">open exposures</div><div class="v" data-testid="summary-open-exposures"></div></div>
    <div class="card"><div class="k">overdue</div><div class="v" data-testid="summary-overdue"></div></div>
    <div class="card"><div class="k">exploited open</div><div class="v" data-testid="summary-exploited-open"></div></div>
    <div class="card"><div class="k">risk</div><div class="v" data-testid="summary-risk"></div></div>
  </div>
  <table>
    <thead><tr><th>Package</th><th>Version</th><th>Fix by</th><th>State</th></tr></thead>
    <tbody data-testid="exposures"></tbody>
  </table>
</div>
<script>
(function () {
  "use strict";
  var tokenInput = document.getElementById("dashboard-token");
  var openBtn = document.querySelector('[data-testid="dashboard-open"]');
  var refreshBtn = document.querySelector('[data-testid="dashboard-refresh"]');
  var ecoSelect = document.querySelector('[data-testid="exposures-ecosystem"]');
  var errorBox = document.getElementById("dashboard-error");
  var content = document.getElementById("dashboard-content");
  var summaryIds = ["summary-day", "summary-open-exposures", "summary-overdue", "summary-exploited-open", "summary-risk"];
  var summaryKeys = ["day", "open_exposures", "overdue", "exploited_open", "risk"];
  var exposuresBox = document.querySelector('[data-testid="exposures"]');

  function clearShown() {
    content.classList.add("hidden");
    exposuresBox.textContent = "";
    for (var i = 0; i < summaryIds.length; i++) {
      var el = document.querySelector('[data-testid="' + summaryIds[i] + '"]');
      if (el) el.textContent = "";
    }
  }

  function showError(message) {
    clearShown();
    errorBox.textContent = message || "Request failed";
    errorBox.hidden = false;
  }

  function hideError() {
    errorBox.hidden = true;
    errorBox.textContent = "";
  }

  function api(path, token) {
    return fetch(path, {
      method: "GET",
      headers: { "Authorization": "Bearer " + token },
      cache: "no-store"
    }).then(function (res) {
      if (!res.ok) {
        var err = new Error("HTTP " + res.status);
        err.status = res.status;
        throw err;
      }
      return res.json();
    });
  }

  function stateOf(e) {
    if (e.exploited) return "exploited";
    if (e.overdue) return "overdue";
    return "open";
  }

  function renderExposures(list) {
    exposuresBox.textContent = "";
    for (var i = 0; i < list.length; i++) {
      var e = list[i];
      var prefix = "exposure-" + e.deployment_id + "/" + e.advisory_id;
      var tr = document.createElement("tr");
      tr.setAttribute("data-testid", prefix);
      var tdPkg = document.createElement("td");
      tdPkg.setAttribute("data-testid", prefix + "-package");
      tdPkg.textContent = e.ecosystem + " " + e.package;
      var tdVer = document.createElement("td");
      tdVer.setAttribute("data-testid", prefix + "-version");
      tdVer.textContent = e.version;
      var tdDue = document.createElement("td");
      tdDue.setAttribute("data-testid", prefix + "-due");
      tdDue.textContent = String(e.fix_by);
      var tdState = document.createElement("td");
      var st = stateOf(e);
      tdState.setAttribute("data-testid", prefix + "-state");
      tdState.className = "state-" + st;
      tdState.textContent = st;
      tr.appendChild(tdPkg);
      tr.appendChild(tdVer);
      tr.appendChild(tdDue);
      tr.appendChild(tdState);
      exposuresBox.appendChild(tr);
    }
  }

  function load() {
    var token = tokenInput.value;
    var eco = ecoSelect.value;
    var query = "limit=50";
    if (eco !== "") query += "&ecosystem=" + encodeURIComponent(eco);
    return Promise.all([
      api("/summary", token),
      api("/exposures?" + query, token)
    ]).then(function (results) {
      var summary = results[0];
      var exposures = results[1].exposures || [];
      hideError();
      for (var i = 0; i < summaryIds.length; i++) {
        var el = document.querySelector('[data-testid="' + summaryIds[i] + '"]');
        if (el) el.textContent = String(summary[summaryKeys[i]]);
      }
      renderExposures(exposures);
      content.classList.remove("hidden");
      ecoSelect.disabled = false;
    }).catch(function (err) {
      if (err && (err.status === 401 || err.status === 403)) {
        showError("The token is not the ops token.");
      } else {
        showError("Could not load the fleet: " + (err && err.message ? err.message : "error"));
      }
    });
  }

  openBtn.addEventListener("click", function () { load(); });
  refreshBtn.addEventListener("click", function () { load(); });
  ecoSelect.addEventListener("change", function () {
    if (!content.classList.contains("hidden")) load();
  });
})();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Exposure/2.0"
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

    def send_html(self, status, text):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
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
            if isinstance(payload, tuple) and payload and payload[0] == "__html__":
                self.send_html(status, payload[1])
            else:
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
        if path == "/dashboard":
            if method == "GET":
                return 200, ("__html__", DASHBOARD_HTML)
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
            elif segs == ["yanks"] and method == "POST":
                route = "yanks"
            elif segs == ["freezes"] and method == "POST":
                route = "freezes"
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
                "yanks": ("feed",), "freezes": ("team", "ops"),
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
                    "yanks": "yanks", "freezes": "freezes", "exploited": "day",
                    "scans": "scans", "changes": "changes", "plans": "plans"}.get(route)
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

            if route == "freezes" and caller["role"] == "team":
                dep = store.s.deps.get(body["deployment_id"])
                if dep is None or dep["team_id"] != caller["team_id"]:
                    raise ApiError(404, "not_found", "unknown deployment")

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
            if not isinstance(body, dict):
                raise ApiError(422, "validation_failed")
            keys = set(body)
            if not {"package", "version", "day"} <= keys or \
                    not keys <= {"package", "version", "day", "ecosystem"}:
                raise ApiError(422, "validation_failed")
            if not is_str(body["package"]) or not PACKAGE_RE.fullmatch(body["package"]):
                raise ApiError(422, "validation_failed")
            eco = parse_ecosystem(body.get("ecosystem"))
            parse_version(body["version"], eco)
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            return {"ecosystem": eco, "package": body["package"], "version": body["version"],
                    "day": body["day"]}
        if kind == "yanks":
            if not isinstance(body, dict):
                raise ApiError(422, "validation_failed")
            keys = set(body)
            if not {"package", "version", "day"} <= keys or \
                    not keys <= {"package", "version", "day", "ecosystem"}:
                raise ApiError(422, "validation_failed")
            if not is_str(body["package"]) or not PACKAGE_RE.fullmatch(body["package"]):
                raise ApiError(422, "validation_failed")
            eco = parse_ecosystem(body.get("ecosystem"))
            parse_version(body["version"], eco)
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            return {"ecosystem": eco, "package": body["package"], "version": body["version"],
                    "day": body["day"]}
        if kind == "freezes":
            check_obj(body, ("deployment_id", "from", "until", "day"))
            if not is_str(body["deployment_id"]) or not ID_RE.fullmatch(body["deployment_id"]):
                raise ApiError(422, "validation_failed")
            for f in ("from", "until", "day"):
                if not is_int(body[f]) or body[f] < 0:
                    raise ApiError(422, "validation_failed")
            if body["from"] < body["day"] or body["until"] < body["from"]:
                raise ApiError(422, "validation_failed")
            return {"deployment_id": body["deployment_id"], "from": body["from"],
                    "until": body["until"], "day": body["day"]}
        if kind == "advisories":
            if not isinstance(body, dict):
                raise ApiError(422, "validation_failed")
            keys = set(body)
            if not {"advisory_id", "package", "ranges", "severity", "likelihood", "day"} <= keys \
                    or not keys <= {"advisory_id", "package", "ranges", "severity", "likelihood",
                                    "day", "ecosystem"}:
                raise ApiError(422, "validation_failed")
            if not is_str(body["advisory_id"]) or not ID_RE.fullmatch(body["advisory_id"]):
                raise ApiError(422, "validation_failed")
            if not is_str(body["package"]) or not PACKAGE_RE.fullmatch(body["package"]):
                raise ApiError(422, "validation_failed")
            eco = parse_ecosystem(body.get("ecosystem"))
            ranges = body["ranges"]
            if not isinstance(ranges, list) or not (1 <= len(ranges) <= 10):
                raise ApiError(422, "validation_failed")
            out_ranges = []
            for r in ranges:
                check_obj(r, ("introduced", "fixed"))
                i, f = r["introduced"], r["fixed"]
                iv = fv = None
                if i is not None:
                    iv = parse_version(i, eco)
                if f is not None:
                    fv = parse_version(f, eco)
                if iv is not None and fv is not None and not ver_lt(iv, fv):
                    raise ApiError(422, "validation_failed", "introduced not older than fixed")
                out_ranges.append({"introduced": i, "fixed": f})
            if not is_int(body["severity"]) or not (0 <= body["severity"] <= 100):
                raise ApiError(422, "validation_failed")
            if not is_int(body["likelihood"]) or not (0 <= body["likelihood"] <= 1000):
                raise ApiError(422, "validation_failed")
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            return {"advisory_id": body["advisory_id"], "ecosystem": eco,
                    "package": body["package"], "ranges": out_ranges,
                    "severity": body["severity"], "likelihood": body["likelihood"],
                    "day": body["day"]}
        if kind == "scans":
            check_obj(body, ("day", "packages"))
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            if not isinstance(body["packages"], list):
                raise ApiError(422, "validation_failed")
            seen = set()
            pkgs = []
            for p in body["packages"]:
                check_obj(p, ("package", "version"), ("ecosystem",))
                if not is_str(p["package"]) or not PACKAGE_RE.fullmatch(p["package"]):
                    raise ApiError(422, "validation_failed")
                eco = parse_ecosystem(p.get("ecosystem"))
                parse_version(p["version"], eco)
                if (eco, p["package"]) in seen:
                    raise ApiError(422, "validation_failed", "duplicate package")
                seen.add((eco, p["package"]))
                pkgs.append({"ecosystem": eco, "package": p["package"], "version": p["version"]})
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
        if route == "yanks":
            return self.do_yank(body)
        if route == "freezes":
            return self.do_freeze(body)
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
        eco, pkg, ver, day = body["ecosystem"], body["package"], body["version"], body["day"]
        canon = parse_version(ver, eco)
        key = (eco, pkg)
        if any(ver_same(canon, c) for c in s.release_set.get(key, ())):
            raise ApiError(409, "already_released", "already released")
        db.execute("INSERT INTO releases(ecosystem, package, version, day) VALUES (?,?,?,?)",
                   (eco, pkg, ver, day))
        pairs = s.releases.setdefault(key, [])
        pairs.append((canon, ver))
        pairs.sort(key=lambda pair: _VCMP_KEY(pair[0]))
        s.release_set.setdefault(key, []).append(canon)
        if day > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            s.day = day
        return 201, {"release": {"ecosystem": eco, "package": pkg, "version": ver, "day": day}}

    def do_yank(self, body):
        store = self.store
        s, db = store.s, store.db
        eco, pkg, ver, day = body["ecosystem"], body["package"], body["version"], body["day"]
        key = (eco, pkg)
        canon = parse_version(ver, eco)
        released_text = None
        for rcanon, rtext in s.releases.get(key, ()):
            if ver_same(rcanon, canon):
                released_text = rtext
                break
        if released_text is None:
            raise ApiError(409, "unknown_release", "unknown release")
        if any(ver_same(canon, y) for y in s.yanks.get(key, ())):
            raise ApiError(409, "already_yanked", "already yanked")
        db.execute("INSERT INTO yanks(ecosystem, package, version, day) VALUES (?,?,?,?)",
                   (eco, pkg, released_text, day))
        s.yanks.setdefault(key, set()).add(canon)
        if day > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            s.day = day
        return 200, {"yank": {"ecosystem": eco, "package": pkg, "version": released_text,
                              "day": day}}

    def do_freeze(self, body):
        store = self.store
        s, db = store.s, store.db
        dep_id, frm, until, day = body["deployment_id"], body["from"], body["until"], body["day"]
        db.execute("INSERT INTO freezes(deployment_id, from_day, until_day, day) VALUES (?,?,?,?)",
                   (dep_id, frm, until, day))
        s.freezes.setdefault(dep_id, []).append((frm, until))
        if day > s.day:
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            s.day = day
        return 201, {"freeze": {"deployment_id": dep_id, "from": frm, "until": until, "day": day}}

    def do_advisory(self, body):
        store = self.store
        s, db = store.s, store.db
        aid = body["advisory_id"]
        if aid in s.advisories:
            raise ApiError(409, "already_exists", "advisory exists")
        db.execute("INSERT INTO advisories(advisory_id, ecosystem, package, ranges, severity, likelihood, published_day, exploited_day) VALUES (?,?,?,?,?,?,?,NULL)",
                   (aid, body["ecosystem"], body["package"], json.dumps(body["ranges"]),
                    body["severity"], body["likelihood"], body["day"]))
        adv = {"advisory_id": aid, "ecosystem": body["ecosystem"], "package": body["package"],
               "ranges": body["ranges"], "severity": body["severity"],
               "likelihood": body["likelihood"], "published_day": body["day"],
               "exploited_day": None}
        for e in s.sync_advisory(adv):
            db.execute("INSERT INTO exposures VALUES (?,?,?,?,?,?,?)",
                       (e["deployment_id"], e["advisory_id"], e["package"], e["ecosystem"],
                        e["version"], e["opened_day"], e["fix_by"]))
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
            key = (p["ecosystem"], p["package"])
            canon = parse_version(p["version"], p["ecosystem"])
            if not any(ver_same(canon, c) for c in s.release_set.get(key, ())):
                raise ApiError(409, "unknown_release", "unknown release")
        dep_id, day = dep["deployment_id"], body["day"]
        pkgs = sorted(body["packages"], key=lambda p: (p["ecosystem"], p["package"]))
        db.execute("INSERT INTO scans(deployment_id, day, packages) VALUES (?,?,?)",
                   (dep_id, day, json.dumps(pkgs)))
        running = {(p["ecosystem"], p["package"]): p["version"] for p in pkgs}
        ins, dels = s.sync_exposures(dep_id, running, day)
        for key in dels:
            db.execute("DELETE FROM exposures WHERE deployment_id=? AND advisory_id=?", key)
        for e in ins:
            db.execute("INSERT INTO exposures VALUES (?,?,?,?,?,?,?)",
                       (e["deployment_id"], e["advisory_id"], e["package"], e["ecosystem"],
                        e["version"], e["opened_day"], e["fix_by"]))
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
        if st:
            pkgs = [{"ecosystem": eco, "package": p, "version": v}
                    for (eco, p), v in sorted(st[1].items())]
        else:
            pkgs = []
        return {"deployment_id": dep_id, "team_id": dep["team_id"], "criticality": crit,
                "windows": list(wins), "packages": pkgs,
                "last_scan_day": st[0] if st else None}

    def get_exposures(self, caller, query):
        s = self.store.s
        for k in query:
            if k not in ("deployment_id", "limit", "after", "ecosystem"):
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
        eco_filter = None
        if "ecosystem" in query:
            vals = query["ecosystem"]
            if len(vals) != 1 or vals[0] not in ECOSYSTEMS:
                raise ApiError(422, "validation_failed", "bad ecosystem")
            eco_filter = vals[0]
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
            if eco_filter is not None and e["ecosystem"] != eco_filter:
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
                          "yanks", "advisories", "scans", "exposures", "plans", "freezes", "idem",
                          "meta", "sqlite_sequence"):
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
        doc = {"format": "exposure-export", "version": 2}
        with store.lock:
            for t in TABLES:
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
        if not isinstance(doc, dict) or doc.get("format") != "exposure-export" or \
                doc.get("version") not in (1, 2) or \
                set(doc) != set(TABLES) | {"format", "version", "checksum"}:
            raise ApiError(422, "validation_failed", "not an export")
        try:
            version = doc["version"]
            checksum = doc.get("checksum")
            body = {k: v for k, v in doc.items() if k != "checksum"}
            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
            if not isinstance(checksum, str) or \
                    hashlib.sha256(canonical.encode()).hexdigest() != checksum:
                raise ApiError(422, "validation_failed", "checksum mismatch")
            if version == 1:
                doc = upgrade_v1_export(doc)
            for t, cols in COLUMNS.items():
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
                    for t in ("tokens", "used_tokens", "teams", "deployments", "changes",
                              "releases", "yanks", "advisories", "scans", "exposures", "plans",
                              "freezes", "idem", "meta", "sqlite_sequence"):
                        db.execute("DELETE FROM " + t)
                    for t, cols in COLUMNS.items():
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


def _v1_rows(doc, table):
    rows = doc.get(table)
    if not isinstance(rows, list):
        raise ApiError(422, "validation_failed", "bad table")
    for r in rows:
        if not isinstance(r, dict):
            raise ApiError(422, "validation_failed", "bad row")
    return rows


def upgrade_v1_export(doc):
    """Turn a stage-1 export document into the stage-2 shape (every package in plain)."""
    if set(doc) != set(("meta", "tokens", "used_tokens", "teams", "deployments", "changes",
                        "releases", "advisories", "scans", "exposures", "plans", "idem",
                        "sqlite_sequence", "format", "version", "checksum")):
        raise ApiError(422, "validation_failed", "not a stage-1 export")
    out = {t: _v1_rows(doc, t) for t in ("meta", "tokens", "used_tokens", "teams",
                                         "deployments", "changes", "releases", "advisories",
                                         "scans", "exposures", "plans", "idem",
                                         "sqlite_sequence")}
    out["yanks"] = []
    out["freezes"] = []

    releases = []
    for r in out["releases"]:
        if set(r) != {"package", "version", "vkey", "day"}:
            raise ApiError(422, "validation_failed", "bad v1 release")
        if not is_str(r["package"]) or not is_str(r["version"]) or not is_int(r["day"]):
            raise ApiError(422, "validation_failed", "bad v1 release")
        parse_version(r["version"], "plain")
        releases.append({"ecosystem": "plain", "package": r["package"],
                         "version": r["version"], "day": r["day"]})
    out["releases"] = releases

    advisories = []
    for r in out["advisories"]:
        if set(r) != {"advisory_id", "package", "ranges", "severity", "likelihood",
                      "published_day", "exploited_day"}:
            raise ApiError(422, "validation_failed", "bad v1 advisory")
        ranges = json.loads(r["ranges"]) if is_str(r["ranges"]) else None
        if not isinstance(ranges, list):
            raise ApiError(422, "validation_failed", "bad v1 advisory")
        compiled_ranges(ranges, "plain")
        advisories.append({"advisory_id": r["advisory_id"], "ecosystem": "plain",
                           "package": r["package"], "ranges": r["ranges"],
                           "severity": r["severity"], "likelihood": r["likelihood"],
                           "published_day": r["published_day"],
                           "exploited_day": r["exploited_day"]})
    out["advisories"] = advisories

    scans = []
    for r in out["scans"]:
        if set(r) != {"seq", "deployment_id", "day", "packages"}:
            raise ApiError(422, "validation_failed", "bad v1 scan")
        pkgs = json.loads(r["packages"]) if is_str(r["packages"]) else None
        if not isinstance(pkgs, list):
            raise ApiError(422, "validation_failed", "bad v1 scan")
        new_pkgs = []
        for p in pkgs:
            if not isinstance(p, dict) or set(p) != {"package", "version"}:
                raise ApiError(422, "validation_failed", "bad v1 scan package")
            new_pkgs.append({"ecosystem": "plain", "package": p["package"],
                             "version": p["version"]})
        scans.append({"seq": r["seq"], "deployment_id": r["deployment_id"], "day": r["day"],
                      "packages": json.dumps(new_pkgs)})
    out["scans"] = scans

    exposures = []
    for r in out["exposures"]:
        if set(r) != {"deployment_id", "advisory_id", "package", "version", "opened_day",
                      "fix_by"}:
            raise ApiError(422, "validation_failed", "bad v1 exposure")
        exposures.append({"deployment_id": r["deployment_id"], "advisory_id": r["advisory_id"],
                          "package": r["package"], "ecosystem": "plain",
                          "version": r["version"], "opened_day": r["opened_day"],
                          "fix_by": r["fix_by"]})
    out["exposures"] = exposures

    plans = []
    for r in out["plans"]:
        if set(r) != {"day", "slots", "upgrades"}:
            raise ApiError(422, "validation_failed", "bad v1 plan")
        ups = json.loads(r["upgrades"]) if is_str(r["upgrades"]) else None
        if not isinstance(ups, list):
            raise ApiError(422, "validation_failed", "bad v1 plan")
        new_ups = []
        for u in ups:
            if not isinstance(u, dict) or set(u) != {"deployment_id", "package", "version"}:
                raise ApiError(422, "validation_failed", "bad v1 upgrade")
            new_ups.append({"deployment_id": u["deployment_id"], "ecosystem": "plain",
                            "package": u["package"], "version": u["version"]})
        plans.append({"day": r["day"], "slots": r["slots"], "upgrades": json.dumps(new_ups)})
    out["plans"] = plans

    for t, cols in COLUMNS.items():
        if t not in out:
            continue
        if not isinstance(out[t], list):
            raise ApiError(422, "validation_failed", "bad table")
        for r in out[t]:
            if not isinstance(r, dict) or set(r) != set(cols):
                raise ApiError(422, "validation_failed", "bad row")
            if not all(isinstance(r[c], (str, int, type(None))) for c in cols):
                raise ApiError(422, "validation_failed", "bad value")
    return out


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
