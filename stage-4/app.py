#!/usr/bin/env python3
"""Exposure Stage 4 service (Python standard library only)."""
import hashlib
import json
import os
import re
import sqlite3
import threading
import sys
import time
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

    def __init__(self, eco, key, h=None):
        self.eco = eco
        self.key = key
        self._hash = h if h is not None else hash((eco, _hashable(key)))

    def __hash__(self):
        return self._hash

    def __eq__(self, other):
        return isinstance(other, Version) and cmp_versions(self, other) == 0

    def __repr__(self):
        return "Version(%r, %r)" % (self.eco, self.key)


def _hashable(k):
    if isinstance(k, dict):
        return tuple(sorted((kk, _hashable(vv)) for kk, vv in k.items()))
    if isinstance(k, (list, tuple)):
        return tuple(_hashable(x) for x in k)
    return k


_PARSE_CACHE = {}


def parse_version(v, eco="plain"):
    if not is_str(v) or len(v) > 64:
        raise ApiError(422, "validation_failed", "bad version")
    try:
        return _PARSE_CACHE.get((eco, v)) or _parse_version_uncached_cached(v, eco)
    except TypeError:
        raise ApiError(422, "validation_failed", "bad version")


def _parse_version_uncached_cached(v, eco):
    got = _parse_version_uncached(v, eco)
    if len(_PARSE_CACHE) < 200000:
        _PARSE_CACHE[(eco, v)] = got
    return got


def _parse_version_uncached(v, eco):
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
    version TEXT NOT NULL, day INTEGER NOT NULL, requires TEXT NOT NULL DEFAULT '[]',
    PRIMARY KEY (ecosystem, package, version));
CREATE TABLE IF NOT EXISTS yanks (ecosystem TEXT NOT NULL, package TEXT NOT NULL,
    version TEXT NOT NULL, day INTEGER NOT NULL, PRIMARY KEY (ecosystem, package, version));
CREATE TABLE IF NOT EXISTS advisories (advisory_id TEXT PRIMARY KEY, ecosystem TEXT NOT NULL,
    package TEXT NOT NULL, ranges TEXT NOT NULL, severity INTEGER NOT NULL,
    likelihood INTEGER NOT NULL, published_day INTEGER NOT NULL, exploited_day INTEGER,
    amended_day INTEGER, withdrawn_day INTEGER, pub_seq INTEGER NOT NULL DEFAULT 0,
    amended_seq INTEGER, withdrawn_seq INTEGER);
CREATE TABLE IF NOT EXISTS adv_revisions (id INTEGER PRIMARY KEY AUTOINCREMENT,
    advisory_id TEXT NOT NULL, day INTEGER NOT NULL, seq INTEGER NOT NULL,
    ranges TEXT NOT NULL, severity INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS acceptances (id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL, advisory_id TEXT NOT NULL, from_day INTEGER NOT NULL,
    until_day INTEGER NOT NULL, day INTEGER NOT NULL, seq INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS scans (seq INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL, day INTEGER NOT NULL, packages TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS exposures (deployment_id TEXT NOT NULL, advisory_id TEXT NOT NULL,
    package TEXT NOT NULL, ecosystem TEXT NOT NULL, version TEXT NOT NULL,
    opened_day INTEGER NOT NULL, fix_by INTEGER NOT NULL,
    opened_seq INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (deployment_id, advisory_id));
CREATE TABLE IF NOT EXISTS plans (day INTEGER PRIMARY KEY, slots INTEGER NOT NULL,
    upgrades TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS freezes (id INTEGER PRIMARY KEY AUTOINCREMENT,
    deployment_id TEXT NOT NULL, from_day INTEGER NOT NULL, until_day INTEGER NOT NULL,
    day INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS idem (caller TEXT NOT NULL, key TEXT NOT NULL, path TEXT NOT NULL,
    body TEXT NOT NULL, status INTEGER NOT NULL, response TEXT, PRIMARY KEY (caller, key));
CREATE TABLE IF NOT EXISTS events (seq INTEGER PRIMARY KEY AUTOINCREMENT,
    day INTEGER NOT NULL, kind TEXT NOT NULL, dep_id TEXT, adv_id TEXT, payload TEXT);
CREATE TABLE IF NOT EXISTS known_boundaries (k INTEGER PRIMARY KEY, day INTEGER NOT NULL,
    seq INTEGER NOT NULL);
"""

# Tables copied by export/import, in an order safe for foreign-key-free inserts.
TABLES = ("meta", "tokens", "used_tokens", "teams", "deployments", "changes", "releases",
          "yanks", "advisories", "adv_revisions", "acceptances", "scans", "exposures", "plans",
          "freezes", "idem", "sqlite_sequence", "events", "known_boundaries")
COLUMNS = {
    "meta": ("k", "v"), "tokens": ("token", "role", "scope", "team_id"),
    "used_tokens": ("token",), "teams": ("team_id", "token"),
    "deployments": ("deployment_id", "team_id", "criticality", "windows"),
    "changes": ("seq", "deployment_id", "day", "criticality", "windows"),
    "releases": ("ecosystem", "package", "version", "day", "requires"),
    "yanks": ("ecosystem", "package", "version", "day"),
    "advisories": ("advisory_id", "ecosystem", "package", "ranges", "severity", "likelihood",
                   "published_day", "exploited_day", "amended_day", "withdrawn_day", "pub_seq",
                   "amended_seq", "withdrawn_seq"),
    "adv_revisions": ("id", "advisory_id", "day", "seq", "ranges", "severity"),
    "acceptances": ("id", "deployment_id", "advisory_id", "from_day", "until_day", "day", "seq"),
    "scans": ("seq", "deployment_id", "day", "packages"),
    "exposures": ("deployment_id", "advisory_id", "package", "ecosystem", "version",
                  "opened_day", "fix_by", "opened_seq"),
    "plans": ("day", "slots", "upgrades"),
    "freezes": ("id", "deployment_id", "from_day", "until_day", "day"),
    "idem": ("caller", "key", "path", "body", "status", "response"),
    "sqlite_sequence": ("name", "seq"),
    "events": ("seq", "day", "kind", "dep_id", "adv_id", "payload"),
    "known_boundaries": ("k", "day", "seq"),
}
V2_COLUMNS = {t: cols for t, cols in COLUMNS.items()
              if t not in ("events", "exposures", "releases", "adv_revisions", "acceptances",
                           "known_boundaries")}
V2_COLUMNS["advisories"] = ("advisory_id", "ecosystem", "package", "ranges", "severity",
                            "likelihood", "published_day", "exploited_day")
V2_COLUMNS["releases"] = ("ecosystem", "package", "version", "day")
V2_COLUMNS["exposures"] = ("deployment_id", "advisory_id", "package", "ecosystem", "version",
                           "opened_day", "fix_by")
V1_TABLES = ("meta", "tokens", "used_tokens", "teams", "deployments", "changes", "releases",
             "advisories", "scans", "exposures", "plans", "idem", "sqlite_sequence")
EXPORT_VERSION = 4
ALL_TABLES = ("tokens", "used_tokens", "teams", "deployments", "changes", "releases", "yanks",
              "advisories", "adv_revisions", "acceptances", "scans", "exposures", "plans",
              "freezes", "idem", "meta", "sqlite_sequence", "events", "known_boundaries")
EVENT_KINDS = ("advisory", "exploited", "scan", "change", "amend", "withdraw")


class IdemTable:
    """Idempotency records, held in memory and duplicated in SQLite for durability."""

    def __init__(self, db):
        self.db = db
        self.state = None
        self.map = {}
        self.log = []
        for r in db.execute("SELECT * FROM idem"):
            self.map[(r["caller"], r["key"])] = (r["path"], r["body"], r["status"],
                                                 r["response"], 0)

    def get(self, scope, key):
        rec = self.map.get((scope, key))
        return rec[:4] if rec is not None else None

    def put(self, scope, key, path, body, status, response):
        self.db.execute(
            "INSERT OR REPLACE INTO idem(caller, key, path, body, status, response) VALUES (?,?,?,?,?,?)",
            (scope, key, path, body, status, response))
        self.map[(scope, key)] = (path, body, status, response, self.state.db_seq + 1)
        self.state.db_seq += 1
        self.log.append((scope, key))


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
        self.idem.state = self
        self.db_seq = 0       # highest sequence already written to SQLite (0 while idle)
        self.req_map = {}      # (eco, package) -> {Version: [(dep_key, range)]}
        self.seq = 0           # last global event sequence
        self.scan_hist = {}    # deployment_id -> [(day, seq, {key: version text})]
        self.events = []       # [(seq, day, kind, dep_id, adv_id, payload)] in seq order
        self.import_floor = 0  # after an import, known/as_of must be at least this day
        self.import_floor_scan = 0  # after an import, a scan day below this is stale_time
        self.change_by_seq = {}   # seq -> (criticality|None, windows|None, day)
        self._via_cache = {}
        self._via_undo = {}     # late scan undo: same, before that scan
        self._needs_cache = {}
        self._holds_cache = {}
        self.revisions = {}    # unused legacy
        self.rev_hist = {}     # aid -> {(day, seq): (ranges json-able, severity)}
        self.acceptances = {}  # (dep, aid) -> [(from, until, accept_day, seq)]
        self.boundary = {}     # known day -> (boundary_day, boundary_seq)
        self.exploit_set_seq = {}  # aid -> seq of its flag
        self.event_kind_by_seq = {}
        self.moments = {}
        self.now = {}
        self._running_now = {}
        self._last_moment = {}
        self._dep_by_pkg = {}
        self._all_dep_keys = {}
        self._adv_events = {}
        self._adv_state_cache = {}

    # ---- index maintenance ----

    def begin_change(self, day):
        """Snapshot everything a refused request inside the transaction could have changed,
        so Store.rollback_cheap can restore it in memory without a full State.load()."""
        saved = {
            "day": self.day, "seq": self.seq, "raised": self.db_seq,
            "boundary_new": [k for k in range(0, day)] if day is not None else [],
            "boundary_old": {}, "modeled": {}, "now_open": {}, "adv_ids": [], "adv": {},
            "adv_ranges": {}, "rev": {}, "revisions": {}, "adv_events": {},
            "exploit_set_seq": {}, "acceptances": {}, "freezes": {}, "plans": {},
            "teams": {}, "tokens": {}, "used": frozenset(self.used), "releases": set(),
            "yanks": set(), "seq_val": self.seq,
            "all_seqs": frozenset(k[0] for k in self.moments),
        }
        b = self.boundary
        for k in saved["boundary_new"]:
            if k in b:
                saved["boundary_old"][k] = b[k]
        dep_ids = set(self.moments)
        dep_ids.update(self._running_now)
        dep_ids.update(self._all_dep_keys)
        dep_ids.update(self.scan_hist)
        dep_ids.update(k[0] for k in self.now)
        roles = frozenset((info["role"], info["scope"]) for info in self.tokens.values())
        for dep_id in dep_ids:
            pkg_keys = set(self._all_dep_keys.get(dep_id, ()))
            pkg_keys.update(k for _, _, run in self.scan_hist.get(dep_id, ()) for k in run)
            saved["modeled"][dep_id] = {
                "moments": list(self.moments.get(dep_id, ())),
                "all_dep_keys": set(pkg_keys),
                "last": self._last_moment.get(dep_id),
                "running": self._running_now.get(dep_id),
                "pkg_keys": pkg_keys,
                "pkg_present": False,
                "scan_hist": list(self.scan_hist.get(dep_id, ())),
                "now": {k: v for k, v in self.now.items() if k[0] == dep_id},
            }
            for k in pkg_keys:
                if dep_id in self._dep_by_pkg.get(k, ()):
                    saved["modeled"][dep_id]["pkg_present"] = True
        for k, rec in self.now.items():
            saved["now_open"][k] = rec
        for aid, adv in self.advisories.items():
            saved["adv_ids"].append(aid)
            saved["adv"][aid] = dict(adv)
            saved["adv_ranges"][aid] = self.adv_ranges.get(aid)
            saved["rev"][aid] = dict(self.rev_hist.get(aid, {}))
            if aid in self.revisions:
                saved["revisions"][aid] = list(self.revisions[aid])
            if aid in self._adv_events:
                saved["adv_events"][aid] = self._adv_events[aid]
            if aid in self.exploit_set_seq:
                saved["exploit_set_seq"][aid] = self.exploit_set_seq[aid]
        saved["acceptances"] = {k: list(v) for k, v in self.acceptances.items()}
        saved["freezes"] = {k: list(v) for k, v in self.freezes.items()}
        saved["plans"] = {k: dict(v) for k, v in self.plans.items()}
        saved["teams"] = dict(self.teams)
        saved["tokens"] = {tok: dict(info) for tok, info in self.tokens.items()}
        saved["releases"] = set(self.releases)
        saved["yanks"] = set(self.yanks)
        saved["roles"] = roles
        return saved

    def record_boundary(self, day):
        """The highest accepted day is about to rise to `day` (first reaching it): every
        earlier day `k` not yet recorded now knows everything accepted so far — every
        moment with sequence at most `self.seq` (the accepting request's own moment will
        have a higher sequence)."""
        b = self.boundary
        for k in range(0, day):
            if k not in b:
                b[k] = (self.day, self.seq)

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

    def needs(self, key, ver):
        """What the release (key, ver) requires: [(dep_key, range dict)] or None."""
        eco, pkg = key
        if not isinstance(ver, Version):
            cache = self._needs_cache
            ck = (key, ver)
            if ck in cache:
                return cache[ck]
            ver = parse_version(ver, eco)
            table = self.req_map.get(key)
            res = None
            if table:
                res = table.get(ver)
                if res is None:
                    for k, v in table.items():
                        if ver_same(k, ver):
                            res = v
                            break
            cache[ck] = res
            return res
        table = self.req_map.get(key)
        if not table:
            return None
        if ver in table:
            return table[ver]
        for k, v in table.items():
            if ver_same(k, ver):
                return v
        return None

    def holds(self, dep_key, ver, rng):
        if ver is None:
            return False
        ck = (dep_key, ver, rng.get("introduced"), rng.get("fixed"))
        cache = self._holds_cache
        got = cache.get(ck)
        if got is None:
            if not isinstance(ver, Version):
                ver = parse_version(ver, dep_key[0])
            got = in_ranges(ver, compiled_ranges([rng], dep_key[0]))
            cache[ck] = got
        return got

    def via_for(self, dep_id, running):
        key_cache = (dep_id, tuple(sorted(running.items())))
        cached = self._via_cache.get(key_cache)
        if cached is not None:
            return cached
        edges = {}
        for key, ver in running.items():
            edges[key] = [d for d, _ in (self.needs(key, ver) or ()) if d in running]
        required = {d for found in edges.values() for d in found}
        via = {key: set() for key in running}
        for top in sorted(set(running) - required):
            seen, stack = set(), [top]
            while stack:
                key = stack.pop()
                if key not in seen:
                    seen.add(key)
                    via[key].add(top[1])
                    stack.extend(edges[key])
        out = {key: sorted(names) for key, names in via.items()}
        if len(self._via_cache) > 5000:
            self._via_cache.clear()
        self._via_cache[key_cache] = out
        return out

    def next_seq(self):
        self.seq += 1
        return self.seq

    def record_event(self, seq, day, kind, dep_id=None, adv_id=None, payload=None):
        row = (seq, day, kind, dep_id, adv_id, payload)
        self.events.append(row)
        self.event_kind_by_seq[seq] = kind
        return row

    # ---- stage 4: moments ----
    # Every accepted change is a moment (day, seq): a scan (dep), an advisory publication,
    # amendment, exploit flag or withdrawal (adv, payload carries the state after it).

    def _is_exploit_moment(self, aid, d, sq):
        info = self.event_kind_by_seq.get(sq)
        return info is not None and info == "exploit"

    def apply_late_scan(self, dep_id, run, day, seq, prev_via):
        """A scan dated earlier than every scan of dep_id so far: it changes only what runs
        from its moment `(day, seq)` until the next scan moment `end` of dep_id. Exposures
        that opened at `end` or later, as they stood before, did so with what ran before this
        scan; undo them, then bring the open exposures forward through the window."""
        scans = sorted([h for h in self.scan_hist.get(dep_id, ()) if h[1] != seq],
                       key=lambda h: (h[0], h[1]))
        end = None
        for d, sq, r in scans:
            if (d, sq) > (day, seq):
                end = (d, sq)
                break
        if end is None:
            end = (float("inf"), float("inf"))
        made = self.moments.get(dep_id, [])
        # the state (now) holds records created at >= end or closed in the window; undo all
        affected_adv = set()
        for key in set(run):
            affected_adv.update(self.adv_by_pkg.get(key, ()))
        for aa in list(self.now):
            if aa[0] != dep_id:
                continue
            rec = self.now[aa]
            if (rec["opened_day"], rec["opened_seq"]) >= end:
                affected_adv.add(aa[1])
        for rec in list(made):
            if rec["closed"] is not None and (day, seq) < (rec["closed"], rec["closed_seq"]) < end:
                affected_adv.add(rec["advisory_id"])
        # exposures created at >= end: remove them from the history (before this scan they
        # were created at `end` only if the window leaves the deployment exposed at `end`;
        # reconstruction below recreates them, copies of their earlier selves)
        keep = []
        removed = []
        for rec in made:
            if (rec["opened_day"], rec["opened_seq"]) >= end:
                removed.append(rec)
            else:
                keep.append(rec)
        if removed:
            self.moments[dep_id] = keep
            made = keep
        cur = {a: rec for (d, a), rec in self.now.items() if d == dep_id}
        for rec in removed:
            cur.pop(rec["advisory_id"], None)
        # moments of the window
        wset = [(day, seq, "scan", run)]
        for a in affected_adv:
            for d, sq in self.adv_events(a):
                if (day, seq) < (d, sq) < end:
                    wset.append((d, sq, "adv", a))
        wset.sort(key=lambda m: (m[0], m[1]))
        if prev_via is None:
            prev_via = {}
        live_running = run
        live_via = self.via_for(dep_id, run)
        advs = self.advisories
        for d, sq, kind, what in wset:
            at = (d, sq)
            if kind == "scan":
                live_running, live_via = what, self.via_for(dep_id, what)
                check = set()
                for key in live_running:
                    check.update(self.adv_by_pkg.get(key, ()))
                check |= set(cur)
            else:
                check = {what}
            for changed in sorted(check):
                adv = advs[changed]
                key = (adv["ecosystem"], adv["package"])
                v = live_running.get(key)
                st = self.adv_state_at(changed, at)
                rec = cur.get(changed)
                if v is None or st is None or not in_ranges(parse_version(v, key[0]), st[0]):
                    if rec is not None:
                        rec["closed"] = d
                        rec["closed_seq"] = sq
                        del cur[changed]
                    continue
                if rec is None:
                    rec = {"deployment_id": dep_id, "advisory_id": changed, "key": key,
                           "opened_day": d, "opened_seq": sq, "closed": None,
                           "closed_seq": None, "changes": []}
                    cur[changed] = rec
                    made.append(rec)
                via = live_via.get(key, [])
                ch = rec["changes"]
                if ch and ch[-1][0] == d:
                    if ch[-1][2] == v and ch[-1][3] == via:
                        continue
                    ch.pop()
                if not ch or ch[-1][2:] != [v, via]:
                    ch.append([d, sq, v, list(via)])
        for aid, rec in cur.items():
            self.now[(dep_id, aid)] = rec

    def accept_until(self, dep_id, aid, day, before=None):
        """Highest `until` among the acceptances of (dep, aid) covering `day`, accepted before
        the moment `before` (None: all)."""
        best = None
        for (frm, until, d, sq) in self.acceptances.get((dep_id, aid), ()):
            if before is not None and sq > before:
                continue
            if frm <= day <= until:
                if best is None or until > best:
                    best = until
        return best

    def knew_limit(self, known):
        """The highest sequence number accepted before the service first accepted a request
        whose day was greater than `known` (None: nothing has been accepted beyond it)."""
        b = self.boundary.get(known)
        if b is not None:
            return b[1]
        return None

    def rows_at(self, day, known=None):
        """{(dep, aid): row} of the exposures open at the end of `day`: as they are now, or
        as the service knew them at the end of `known`."""
        if known is not None:
            cut = self.knew_limit(known)
            if cut is not None:
                return self.rows_known(day, cut)
        rows = {}
        for dep_id, made in self.moments.items():
            for rec in made:
                if rec["opened_day"] > day:
                    continue
                if rec["closed"] is not None and rec["closed"] <= day:
                    continue
                row = self._row(rec, dep_id, rec["advisory_id"], day, None)
                if row is not None:
                    rows[(dep_id, rec["advisory_id"])] = row
        return rows

    def rows_known(self, day, cut):
        """The exposures open at the end of `day` as known at sequence `cut`: replay the
        requests accepted up to `cut` (their day is at most `known`), never later ones."""
        # accept order is sequence order; the moments are (day, seq) pairs of those events
        scans = {}
        for dep_id, hist in self.scan_hist.items():
            scans[dep_id] = [(d, sq, run) for d, sq, run in hist if sq <= cut]
        adv_mom = {}
        for aid in self.advisories:
            evs = [(d, sq) for d, sq in self.adv_events(aid) if sq <= cut]
            if evs:
                adv_mom[aid] = evs
        rows = {}
        nt = float("inf")
        for dep_id, sc in scans.items():
            if not sc:
                continue
            sc.sort(key=lambda x: (x[0], x[1]))
            relevant = set()
            for _, _, run in sc:
                for key in run:
                    relevant.update(self.adv_by_pkg.get(key, ()))
            moments = [(d, sq, "scan", run) for d, sq, run in sc]
            for aid in relevant:
                for d, sq in adv_mom.get(aid, ()):
                    moments.append((d, sq, "adv", aid))
            moments.sort(key=lambda m: (m[0], m[1]))
            running, via = None, {}
            held = {}
            made = []
            for d, sq, kind, what in moments:
                if kind == "scan":
                    running, via = what, self.via_for(dep_id, what)
                    check = set()
                    for key in running:
                        check.update(self.adv_by_pkg.get(key, ()))
                    check |= set(held)
                else:
                    check = {what}
                at = (d, sq)
                for changed in sorted(check):
                    adv = self.advisories[changed]
                    key = (adv["ecosystem"], adv["package"])
                    v = (running or {}).get(key)
                    st_cut = self.adv_state_at_cut(changed, d, sq)
                    rngs = st_cut[0] if st_cut is not None else None
                    rec = held.get(changed)
                    if v is None or rngs is None or not in_ranges(parse_version(v, key[0]), rngs):
                        if rec is not None:
                            rec["closed"] = d
                            del held[changed]
                        continue
                    if rec is None:
                        rec = {"deployment_id": dep_id, "advisory_id": changed, "key": key,
                               "opened_day": d, "opened_seq": sq, "closed": None,
                               "changes": []}
                        held[changed] = rec
                        made.append(rec)
                    ch = rec["changes"]
                    if ch and ch[-1][0] == d:
                        if ch[-1][2] == v and ch[-1][3] == via.get(key, []):
                            continue
                        ch.pop()
                    if not ch or ch[-1][2:] != [v, via.get(key, [])]:
                        ch.append([d, sq, v, list(via.get(key, []))])
            for rec in made:
                aid = rec["advisory_id"]
                if rec["opened_day"] <= day and (rec["closed"] is None or rec["closed"] > day):
                    row = self._row(rec, dep_id, aid, day, cut)
                    if row is not None:
                        rows[(dep_id, aid)] = row
        return rows

    def adv_state_at_cut(self, aid, d, sq):
        adv = self.advisories[aid]
        # state of the advisory at moment (d,sq) among events accepted up to sq
        if (adv["published_day"], adv["pub_seq"]) > (d, sq) or adv["published_day"] > d:
            return None
        if adv["withdrawn_seq"] is not None and adv["withdrawn_seq"] <= sq and \
                (adv["withdrawn_day"], adv["withdrawn_seq"]) <= (d, sq):
            return None
        rh = self.rev_hist.get(aid) or {}
        best_k = None
        for k in rh:
            if k <= (d, sq) and k[1] <= sq and (best_k is None or k > best_k):
                best_k = k
        if best_k is None:
            return None if rh else (self.adv_ranges[aid], adv["severity"])
        rngs, sev = rh[best_k]
        if isinstance(rngs, list):
            rngs = compiled_ranges(rngs, adv["ecosystem"])
        return (rngs, sev)

    def adv_ranges_cut(self, aid, cut):
        """Ranges of `aid` at the earliest of its moments up to `cut`: current state at that
        moment in acceptance order (a moment is (day, seq) of the event accepted at seq)."""
        adv = self.advisories[aid]
        if (adv["published_day"], adv["pub_seq"]) > (float("inf"), cut) or \
                adv["published_day"] > float("inf"):
            return None
        # events of this advisory up to seq `cut` in event order (day, seq)
        state = None
        evs = []
        if adv["pub_seq"] <= cut:
            evs.append((adv["published_day"], adv["pub_seq"]))
        for k in (self.rev_hist.get(aid) or {}):
            if k[1] <= cut:
                evs.append(k)
        if adv["withdrawn_seq"] is not None and adv["withdrawn_seq"] <= cut:
            evs.append((adv["withdrawn_day"], adv["withdrawn_seq"]))
        if not evs:
            return None
        evs.sort()
        k = evs[-1]
        if adv["withdrawn_seq"] is not None and k == (adv["withdrawn_day"], adv["withdrawn_seq"]):
            return None
        rngs = (self.rev_hist.get(aid) or {}).get(k)
        if rngs is None:
            return self.adv_ranges[aid]
        r = rngs[0]
        if isinstance(r, list):
            r = compiled_ranges(r, adv["ecosystem"])
        return r

    def _row(self, rec, dep_id, aid, day, cut):
        """The exposure record of `rec` on `day`, known as of sequence `cut` (None: now).
        `cut` bounds what was accepted: a moment counts when its sequence is at most `cut`."""
        best = None
        for d, sq, v, via in rec["changes"]:
            if d <= day and (cut is None or sq <= cut):
                best = (d, sq, v, via)
        if best is None:
            return None
        v, via = best[2], best[3]
        adv = self.advisories[aid]
        # the advisory's severity on `day`: the last amendment (whose day is at most `day`)
        # accepted by `cut`/now; for a read of now every amendment accepted so far counts
        # from the day it took effect.
        sev = self.sev_on(aid, day, cut)
        if sev is None:
            sev = adv["severity"]
        due = fix_by(rec["opened_day"], sev)
        ed = adv["exploited_day"]
        if cut is not None and ed is not None:
            es = self.exploit_set_seq.get(aid)
            if es is not None and es > cut:
                ed = None
        exploited = ed is not None and ed <= day
        until = self.accept_until(dep_id, aid, day, before=cut)
        key = rec["key"]
        return {"deployment_id": dep_id, "advisory_id": aid, "ecosystem": key[0],
                "package": key[1], "version": v, "via": list(via),
                "opened_day": rec["opened_day"], "fix_by": due, "exploited": exploited,
                "overdue": day > due and until is None, "accepted_until": until}

    def sev_on(self, aid, day, cut=None):
        """The severity of `aid` on `day` as of sequence `cut` (None: now)."""
        adv = self.advisories[aid]
        best_k = None
        for k in (self.rev_hist.get(aid) or {}):
            if k[0] <= day and (cut is None or k[1] <= cut):
                if best_k is None or k > best_k:
                    best_k = k
        if best_k is None:
            if not self.rev_hist.get(aid):
                return adv["severity"]
            return None
        return self.rev_hist[aid][best_k][1]

    def compute_moments(self):
        self.moments = {}
        self.now = {}
        self._running_now = {}
        self._last_moment = {}
        self._dep_by_pkg = {}
        self._all_dep_keys = {}
        for dep_id in self.scan_hist:
            self.recompute_dep(dep_id)

    def _advance(self, dep_id, d, sq, kind, what):
        """Advance a deployment's exposure state by one moment `(d, sq)` that is later than
        every moment already applied: a scan (kind "scan", what=run) or an advisory change
        (kind "adv", what=advisory_id)."""
        made = self.moments.setdefault(dep_id, [])
        cur = {a: rec for (dd, a), rec in self.now.items() if dd == dep_id}
        at = (d, sq)
        if kind == "scan":
            running = what
            via = self.via_for(dep_id, running)
            check = set()
            for key in running:
                check.update(self.adv_by_pkg.get(key, ()))
            check |= set(cur)
            self._running_now[dep_id] = (running, via)
        else:
            rn = self._running_now.get(dep_id)
            if rn is None:
                # latest scan up to the moment
                hist = [h for h in self.scan_hist.get(dep_id, ()) if (h[0], h[1]) <= at]
                if hist:
                    h = max(hist, key=lambda h: (h[0], h[1]))
                    rn = (h[2], self.via_for(dep_id, h[2]))
                else:
                    rn = ({}, {})
                self._running_now[dep_id] = rn
            running, via = rn
            check = {what}
        for changed in sorted(check):
            adv = self.advisories[changed]
            key = (adv["ecosystem"], adv["package"])
            v = running.get(key) if running else None
            st = self.adv_state_at(changed, at)
            rec = cur.get(changed)
            if v is None or st is None or not in_ranges(parse_version(v, key[0]), st[0]):
                if rec is not None:
                    rec["closed"] = d
                    rec["closed_seq"] = sq
                    del cur[changed]
                continue
            if rec is None:
                rec = {"deployment_id": dep_id, "advisory_id": changed, "key": key,
                       "opened_day": d, "opened_seq": sq, "closed": None,
                       "closed_seq": None, "changes": []}
                cur[changed] = rec
                made.append(rec)
            via_v = via.get(key, [])
            ch = rec["changes"]
            if ch and ch[-1][0] == d:
                if ch[-1][2] == v and ch[-1][3] == via_v:
                    continue
                ch.pop()
            if not ch or ch[-1][2:] != [v, via_v]:
                ch.append([d, sq, v, list(via_v)])
        for k in [k for k in self.now if k[0] == dep_id]:
            del self.now[k]
        for aid, rec in cur.items():
            self.now[(dep_id, aid)] = rec
        prev = self._last_moment.get(dep_id)
        if prev is None or prev < at:
            self._last_moment[dep_id] = at

    def recompute_dep(self, dep_id):
        """Recompute one deployment's exposure history, moment by moment."""
        scans = self.scan_hist.get(dep_id)
        if not scans:
            self.moments[dep_id] = []
            for k in [k for k in self.now if k[0] == dep_id]:
                del self.now[k]
            return
        old_open = {k[0]: k[1] for k in self.now if k[0] == dep_id}
        scans_sorted = sorted(scans, key=lambda s: (s[0], s[1]))
        # moments that can touch this deployment's exposure state, in moment order:
        # its scans; each advisory's publication/amendment/withdrawal while it runs the
        # advisory's package; and an exploit flag for an exposure it holds
        relevant = set()
        for _, _, run in scans_sorted:
            for key in run:
                relevant.update(self.adv_by_pkg.get(key, ()))
        moment_set = {}
        for d, sq, run in scans_sorted:
            moment_set[(d, sq)] = ("scan", run)
        for a in relevant:
            adv = self.advisories[a]
            key = (adv["ecosystem"], adv["package"])
            for d, sq in self.adv_events(a):
                if (d, sq) in moment_set:
                    continue
                moment_set[(d, sq)] = ("adv", a)
        # when an exploit flag changes nothing visible in an exposure record, the LEAST such
        # moment can be dropped so long as one with the same (aid, day) is dropped; simpler:
        # keep one exploit moment per (aid, day): the first
        dropped = set()
        seen_flag = set()
        for (d, sq), (kind, what) in moment_set.items():
            if kind == "adv":
                aid = what
                # is this an exploit flag? no advisory revision or withdrawal at this moment
                if self._is_exploit_moment(aid, d, sq):
                    ak = (aid, d)
                    if ak in seen_flag:
                        dropped.add((d, sq))
                    seen_flag.add(ak)
        for k in dropped:
            del moment_set[k]
        live = {"running": None, "via": {}, "held": {}}
        made = []
        advs = self.advisories
        for (d, sq), (kind, what) in sorted(moment_set.items()):
            if kind == "scan":
                running, via = what, self.via_for(dep_id, what)
                live["running"], live["via"] = running, via
                check = set()
                for key in running:
                    check.update(self.adv_by_pkg.get(key, ()))
                check |= set(live["held"])
            else:
                check = {what}
            at = (d, sq)
            rnow = live["running"] or {}
            for changed in sorted(check):
                adv = advs[changed]
                key = (adv["ecosystem"], adv["package"])
                v = rnow.get(key)
                st = self.adv_state_at(changed, at)
                rec = live["held"].get(changed)
                if v is None or st is None or not in_ranges(parse_version(v, key[0]), st[0]):
                    if rec is not None:
                        rec["closed"] = d
                        rec["closed_seq"] = sq
                        del live["held"][changed]
                    continue
                if rec is None:
                    rec = {"deployment_id": dep_id, "advisory_id": changed, "key": key,
                           "opened_day": d, "opened_seq": sq, "closed": None,
                           "closed_seq": None, "changes": []}
                    live["held"][changed] = rec
                    made.append(rec)
                via = live["via"].get(key, [])
                ch = rec["changes"]
                if ch and ch[-1][0] == d:
                    if ch[-1][2] == v and ch[-1][3] == via:
                        continue
                    ch.pop()
                if not ch or ch[-1][2:] != [v, via]:
                    ch.append([d, sq, v, list(via)])
        self.moments[dep_id] = made
        for k in [k for k in self.now if k[0] == dep_id]:
            del self.now[k]
        for aid, rec in live["held"].items():
            self.now[(dep_id, aid)] = rec
        for key in self._all_dep_keys.get(dep_id, ()):
            self._dep_by_pkg.setdefault(key, set()).discard(dep_id)
        self._all_dep_keys[dep_id] = {k for _, _, run in scans for k in run}
        for key in self._all_dep_keys[dep_id]:
            self._dep_by_pkg.setdefault(key, set()).add(dep_id)
        if live["running"] is not None:
            self._running_now[dep_id] = (live["running"], live["via"])
        if moment_set:
            self._last_moment[dep_id] = max(moment_set)

    def running_at(self, dep_id, at):
        """What dep_id ran at moment `at`: its last scan up to `at`, or None."""
        best = None
        for d, sq, run in self.scan_hist.get(dep_id, ()):
            if (d, sq) <= at and (best is None or (d, sq) > best[0]):
                best = ((d, sq), run)
        return dict(best[1]) if best else None

    def adv_state_at(self, aid, at):
        """(ranges, severity) of advisory `aid` at moment `at`: its last amendment up to `at`,
        or those it was published with; None before publication or after withdrawal."""
        ck = (aid, at)
        cache = self._adv_state_cache
        if ck in cache:
            return cache[ck]
        adv = self.advisories[aid]
        if (adv["published_day"], adv["pub_seq"]) > at or adv["published_day"] > at[0]:
            cache[ck] = None
            return None
        rh = self.rev_hist.get(aid) or {}
        best_k = None
        if not rh:
            # an advisory carried in from an older export: no amendments, ranges as recorded
            out = (self.adv_ranges[aid], adv["severity"])
            cache[ck] = out
            return out
        for k in rh:
            if k <= at and (best_k is None or k > best_k):
                best_k = k
        if best_k is None:
            cache[ck] = None
            return None
        if adv["withdrawn_seq"] is not None and \
                (adv["withdrawn_day"], adv["withdrawn_seq"]) <= at and \
                (adv["withdrawn_day"], adv["withdrawn_seq"]) > best_k:
            cache[ck] = None
            return None
        rngs, sev = rh[best_k]
        if isinstance(rngs, list):
            rngs = compiled_ranges(rngs, adv["ecosystem"])
        out = (rngs, sev)
        cache[ck] = out
        return out

    def adv_state_by_day(self, aid, day, limit=None):
        """(ranges, severity) of `aid` as of `day`: the last amendment whose `day` is at
        most `day` and which was accepted by moment `limit` (None: now). Compiled ranges."""
        adv = self.advisories[aid]
        rh = self.rev_hist.get(aid) or {}
        if not rh:
            return (self.adv_ranges[aid], adv["severity"])
        best_k = None
        for k in rh:
            if k[0] > day:
                continue
            if limit is not None and (k > limit):
                continue
            if best_k is None or k > best_k:
                best_k = k
        if best_k is None:
            return None
        rngs, sev = rh[best_k]
        if isinstance(rngs, list):
            rngs = compiled_ranges(rngs, adv["ecosystem"])
        return (rngs, sev)

    def adv_events(self, aid):
        """Moments at which an advisory changes: publication, amendments, withdrawal. An
        exploit flag does not change what is exposed; it only changes `exploited`."""
        evs = self._adv_events.get(aid)
        if evs is None:
            adv = self.advisories[aid]
            app = [(adv["published_day"], adv["pub_seq"])]
            for k in (self.rev_hist.get(aid) or {}):
                if k != (adv["published_day"], adv["pub_seq"]):
                    app.append(k)
            if adv["withdrawn_seq"] is not None:
                app.append((adv["withdrawn_day"], adv["withdrawn_seq"]))
            app = sorted(set(app))
            evs = app
            self._adv_events[aid] = evs
        return evs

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
            wins = json.loads(r["windows"]) if r["windows"] is not None else None
            st.changes.setdefault(r["deployment_id"], []).append(
                (r["day"], r["criticality"], wins))
            st.change_by_seq[r["seq"]] = (r["criticality"], wins, r["day"])
        for r in db.execute("SELECT ecosystem AS eco, package, version, day, requires FROM releases ORDER BY rowid"):
            key = (r["eco"], r["package"])
            canon = parse_version(r["version"], r["eco"])
            st.releases.setdefault(key, []).append((canon, r["version"]))
            st.release_set.setdefault(key, []).append(canon)
            reqs = json.loads(r["requires"]) if r["requires"] else []
            if reqs:
                st.req_map.setdefault(key, {})[canon] = [
                    ((r["eco"], q["package"]), q["range"]) for q in reqs]
        for key in st.releases:
            st.releases[key].sort(key=lambda pair: _VCMP_KEY(pair[0]))
        for r in db.execute("SELECT * FROM yanks"):
            st.yanks.setdefault((r["ecosystem"], r["package"]), set()).add(
                parse_version(r["version"], r["ecosystem"]))
        for r in db.execute("SELECT * FROM advisories ORDER BY rowid"):
            adv = {"advisory_id": r["advisory_id"], "ecosystem": r["ecosystem"],
                   "package": r["package"], "ranges": json.loads(r["ranges"]),
                   "severity": r["severity"], "likelihood": r["likelihood"],
                   "published_day": r["published_day"], "exploited_day": r["exploited_day"],
                   "amended_day": r["amended_day"], "withdrawn_day": r["withdrawn_day"],
                   "pub_seq": r["pub_seq"] or 0, "amended_seq": r["amended_seq"],
                   "withdrawn_seq": r["withdrawn_seq"]}
            st.advisories[adv["advisory_id"]] = adv
            st.adv_by_pkg.setdefault((adv["ecosystem"], adv["package"]), []).append(
                adv["advisory_id"])
            st.adv_ranges[adv["advisory_id"]] = compiled_ranges(adv["ranges"], adv["ecosystem"])
        for aid, adv in st.advisories.items():
            rh = st.rev_hist.setdefault(aid, {})
            rows = list(db.execute("SELECT * FROM adv_revisions WHERE advisory_id=? ORDER BY seq", (aid,)))
            amended = adv["amended_seq"] is not None
            for r in rows:
                if r["seq"] == adv["pub_seq"]:
                    rh[(adv["published_day"], adv["pub_seq"])] = (json.loads(r["ranges"]), r["severity"])
                else:
                    rh[(r["day"], r["seq"])] = (json.loads(r["ranges"]), r["severity"])
            if (adv["published_day"], adv["pub_seq"]) not in rh:
                rh[(adv["published_day"], adv["pub_seq"])] = (adv["ranges"], adv["severity"])
        for r in db.execute("SELECT * FROM adv_revisions ORDER BY seq"):
            aid = r["advisory_id"]
            try:
                rngs = compiled_ranges(json.loads(r["ranges"]), st.advisories[aid]["ecosystem"])
            except Exception:
                continue
            st.revisions.setdefault(aid, []).append(((r["day"], r["seq"]), rngs, r["severity"]))
        for r in db.execute("SELECT * FROM acceptances ORDER BY id"):
            st.acceptances.setdefault((r["deployment_id"], r["advisory_id"]), []).append(
                (r["from_day"], r["until_day"], r["day"], r["seq"]))
        for r in db.execute("SELECT k, day, seq FROM known_boundaries"):
            st.boundary[r["k"]] = (r["day"], r["seq"])
        scan_event = {}
        for r in db.execute("SELECT seq, day, kind, dep_id, adv_id, payload FROM events ORDER BY seq"):
            payload = json.loads(r["payload"]) if r["payload"] else None
            st.record_event(r["seq"], r["day"], r["kind"], r["dep_id"], r["adv_id"], payload)
            if r["seq"] > st.seq:
                st.seq = r["seq"]
            if r["kind"] == "exploit" and r["adv_id"]:
                st.exploit_set_seq[r["adv_id"]] = r["seq"]
        scan_events = {}
        for seq, day, kind, dep_id, adv_id, payload in st.events:
            if kind == "scan" and dep_id is not None:
                scan_events.setdefault((dep_id, day), []).append(seq)
        used_seq = {}
        for r in db.execute("SELECT seq, deployment_id, day, packages FROM scans ORDER BY seq"):
            run = {(p["ecosystem"], p["package"]): p["version"]
                   for p in json.loads(r["packages"])}
            k = (r["deployment_id"], r["day"])
            idx = used_seq.get(k, 0)
            used_seq[k] = idx + 1
            evs = scan_events.get(k, [])
            eseq = evs[idx] if idx < len(evs) else r["seq"]
            st.scan_hist.setdefault(r["deployment_id"], []).append((r["day"], eseq, run))
        for k in st.scan_hist:
            st.scan_hist[k].sort(key=lambda h: (h[0], h[1]))
        for r in db.execute("SELECT * FROM plans"):
            st.plans[r["day"]] = {"day": r["day"], "slots": r["slots"],
                                  "upgrades": json.loads(r["upgrades"])}
        for r in db.execute("SELECT * FROM freezes ORDER BY id"):
            st.freezes.setdefault(r["deployment_id"], []).append((r["from_day"], r["until_day"]))
        if st.advisories:
            # advisories imported from older exports have no pub_seq: the boundary seq for
            # them is their published day with sequence 0 (they open on their publication day)
            for adv in st.advisories.values():
                if not adv["pub_seq"]:
                    adv["pub_seq"] = 0
        st._adv_state_cache = {}
        st.compute_moments()
        self.s = st

    def rollback(self):
        self.db.execute("ROLLBACK")
        self.load()

    def rollback_cheap(self, saved):
        """ROLLBACK and undo the in-memory changes of a refused request from the snapshot
        taken just before `BEGIN`, without reloading the whole state from SQLite."""
        self.db.execute("ROLLBACK")
        st = self.s
        self._undo_rollback(st, saved)
        st._boundary_done = None

    @staticmethod
    def _undo_rollback(st, saved):
        raised = saved["raised"]
        prev_seq = saved["seq"]
        st.day = saved["day"]
        st.seq = raised
        st._boundary_done = None
        b = st.boundary
        for k in saved["boundary_new"]:
            b.pop(k, None)
        b.update(saved["boundary_old"])
        del st.events[raised:]
        del st.idem.log[raised:]
        idem_keys = [k for k, e in st.idem.map.items() if e[2] > raised]
        for k in idem_keys:
            del st.idem.map[k]
        for dep_id, info in saved["modeled"].items():
            st.moments[dep_id] = info["moments"]
            st._all_dep_keys[dep_id] = info["all_dep_keys"]
            st._last_moment.pop(dep_id, None)
            if info["last"] is not None:
                st._last_moment[dep_id] = info["last"]
            st._running_now.pop(dep_id, None)
            if info["running"] is not None:
                st._running_now[dep_id] = info["running"]
            for k in info["pkg_keys"]:
                if info["pkg_present"]:
                    st._dep_by_pkg.setdefault(k, set()).add(dep_id)
                else:
                    st._dep_by_pkg.get(k, set()).discard(dep_id)
            st.scan_hist[dep_id] = info["scan_hist"]
        for k in [k for k in st.now if k not in saved["now_open"]]:
            del st.now[k]
        st.now = {k: v for k, v in saved["now_open"].items()}
        for k in saved["adv_ids"]:
            adv = st.advisories[k]
            if saved["adv"].get(k) is not None:
                adv.clear()
                adv.update(saved["adv"][k])
            rh = st.rev_hist.setdefault(k, {})
            for mk in [mk for mk in rh if mk[1] > raised]:
                del rh[mk]
            for mk, val in saved["rev"][k].items():
                rh[mk] = val
            if saved["adv_ranges"][k] is not None:
                st.adv_ranges[k] = saved["adv_ranges"][k]
            st.revisions.pop(k, None)
            if saved["revisions"].get(k) is not None:
                st.revisions[k] = saved["revisions"][k]
            st._adv_events.pop(k, None)
            if saved["adv_events"].get(k) is not None:
                st._adv_events[k] = saved["adv_events"][k]
            if k in saved["exploit_set_seq"]:
                st.exploit_set_seq[k] = saved["exploit_set_seq"][k]
            else:
                st.exploit_set_seq.pop(k, None)
        for k, val in saved["acceptances"].items():
            if val is None:
                st.acceptances.pop(k, None)
            else:
                st.acceptances[k] = val
        for k in list(st.freezes):
            if k not in saved["freezes"]:
                del st.freezes[k]
        for k, val in saved["freezes"].items():
            st.freezes[k] = val
        for k, val in saved["plans"].items():
            if val is None:
                st.plans.pop(k, None)
            else:
                st.plans[k] = val
        for k, val in saved["teams"].items():
            if val is None:
                st.teams.pop(k, None)
            else:
                st.teams[k] = val
        for tok in [t for t in st.tokens if t not in saved["tokens"]]:
            del st.tokens[tok]
        for tok, info in saved["tokens"].items():
            st.tokens[tok] = dict(info)
        st.used.clear()
        st.used.update(saved["used"])
        for k in saved["releases"]:
            lst = [pair for pair in st.releases.get(k, []) if _VCMP_KEY(pair[0]) < raised]
            if lst:
                st.releases[k] = lst
            else:
                st.releases.pop(k, None)
            rs = [c for c in st.release_set.get(k, []) if _VCMP_KEY(c) < raised]
            if rs:
                st.release_set[k] = rs
            else:
                st.release_set.pop(k, None)
            rm = st.req_map.get(k)
            if rm is not None:
                for c in [c for c in rm if _VCMP_KEY(c) >= raised]:
                    del rm[c]
                if not rm:
                    st.req_map.pop(k, None)
        for k in saved["yanks"]:
            ys = st.yanks.get(k)
            if ys is not None:
                for v in [v for v in ys if _VCMP_KEY(v) >= raised]:
                    ys.discard(v)
                if not ys:
                    st.yanks.pop(k, None)
        st.db_seq = raised
        st.seq = prev_seq


def _up_pkg(u):
    return (u["ecosystem"], u["package"])


def _broken_dep(st, dep_id, upgrades, running, req_cache=None):
    """First requirement on or of a package the upgrades of dep_id move that does not hold
    once they are carried out together, or None. `running` maps key -> Version."""
    trial = dict(running)
    moved = set()
    for u in upgrades:
        if u["deployment_id"] == dep_id:
            key = (u["ecosystem"], u["package"])
            if key in trial:
                trial[key] = u["version"] if isinstance(u["version"], Version) else parse_version(u["version"], key[0])
                moved.add(key)
    if not moved:
        return None
    cache = req_cache if req_cache is not None else {}
    rc = cache.get(dep_id)
    if rc is None:
        rc = {}
        cache[dep_id] = rc
    for k in moved:
        v = trial[k]
        rk = rc.get(k)
        if rk is None:
            rk = {}
            rc[k] = rk
        reqs = rk.get(v)
        if reqs is None:
            reqs = st.needs(k, v)
            rk[v] = reqs
        for dep, rng in (reqs or ()):
            if not st.holds(dep, trial.get(dep), rng):
                return (k, dep, rng)
    for k, v in trial.items():
        if k in moved:
            continue
        rk = rc.get(k)
        if rk is None:
            rk = {}
            rc[k] = rk
        reqs = rk.get(v)
        if reqs is None:
            reqs = st.needs(k, v)
            rk[v] = reqs
        for dep, rng in (reqs or ()):
            if dep in moved and not st.holds(dep, trial.get(dep), rng):
                return (k, dep, rng)
    return None


def rule3_ok(st, dep_id, running, upgrades, req_cache=None):
    return _broken_dep(st, dep_id, upgrades, running, req_cache) is None


def plan_cost(st, upgrades):
    grouped = set()
    plain = 0
    for u in upgrades:
        eco = u["ecosystem"]
        if eco == "plain":
            plain += 1
        else:
            ver = u["version"]
            if not isinstance(ver, Version):
                ver = parse_version(ver, eco)
            grouped.add((eco, u["package"], ver))
    return len(grouped) + plain


def _slots_of(st, eco, pkg, canon, base_grouped, base_plain, chosen):
    grouped = set(base_grouped)
    plain = base_plain
    for k, val in chosen.items():
        cv = val[0]
        if k[0] == "plain":
            plain += 1
        else:
            grouped.add((k[0], k[1], cv))
    return len(grouped) + plain


def _broken_full(st, dep_id, trial, moved, needs_cache):
    """First requirement, on or of a moved package, that does not hold in `trial`."""
    def ns(k, v):
        ck = (k, v)
        got = needs_cache.get(ck)
        if got is None:
            got = st.needs(k, v) or ()
            needs_cache[ck] = got
        return got
    for k in moved:
        v = trial[k]
        for dep, rng in ns(k, v):
            if not st.holds(dep, trial.get(dep), rng):
                return (k, dep, rng)
    for k, v in trial.items():
        if k in moved:
            continue
        for dep, rng in ns(k, v):
            if dep in moved and not st.holds(dep, trial.get(dep), rng):
                return (k, dep, rng)
    return None


def closing_set(st, upgrades, slots, done, dep_id, targets, key, running, adv_ranges=()):
    """Rule 4 (stage 4): the fewest upgrades of dep_id that rule 3 lets join `upgrades`
    together within `slots`, moving `key` to one of `targets` ([(Version, text)] oldest
    first) and closing the exposure. `upgrades` is the plan list; returns the upgrades to
    add, or None."""
    base_slots = plan_cost(st, upgrades)
    if base_slots >= slots:
        return None
    base_grouped = set()
    base_plain = 0
    existing_u = {}
    for u in upgrades:
        eco = u["ecosystem"]
        if eco == "plain":
            base_plain += 1
        else:
            v = u["version"] if isinstance(u["version"], Version) else parse_version(u["version"], eco)
            base_grouped.add((eco, u["package"], v))
        if u["deployment_id"] == dep_id:
            existing_u[(eco, u["package"])] = u["version"] if isinstance(u["version"], Version) \
                else parse_version(u["version"], eco)
    if key in existing_u:
        return None
    released = st.released_sorted
    needs_cache = {}

    def newer(pkg):
        base_v = running.get(pkg)
        if base_v is None:
            return []
        out = []
        for canon, text in released.get(pkg, ()):
            if ver_gt(canon, base_v):
                out.append((canon, text))
        return out

    newer_cache = {}

    def newer_d(pkg):
        got = newer_cache.get(pkg)
        if got is None:
            got = newer(pkg)
            newer_cache[pkg] = got
        return got

    seen = set()
    best = [None]
    budget = [4000]

    def search(chosen):
        if budget[0] <= 0:
            return
        budget[0] -= 1
        sig = frozenset(chosen.items())
        if sig in seen:
            return
        seen.add(sig)
        c = _slots_of(st, None, None, None, base_grouped, base_plain, chosen)
        if c > slots:
            return
        if best[0] is not None and (len(chosen), c) >= best[0][:2]:
            return
        trial = dict(running)
        moved = set()
        for k, uv in existing_u.items():
            trial[k] = uv
            moved.add(k)
        for k, (cv, tv) in chosen.items():
            trial[k] = cv
            moved.add(k)
        if key in trial and in_ranges(trial[key], adv_ranges):
            return
        problem = _broken_full(st, dep_id, trial, moved, needs_cache)
        if problem is None:
            best[0] = (len(chosen), c, dict(chosen))
            return
        holder, dep, rng = problem
        # options: move the required package into range, or the requiring package to any
        # newer release that keeps its own requirements holding
        if dep in running and dep not in chosen and dep not in existing_u:
            tries = 0
            for cv, tv in newer_d(dep):
                if st.holds(dep, cv, rng):
                    nc = dict(chosen)
                    nc[dep] = (cv, tv)
                    search(nc)
                    tries += 1
                    if budget[0] <= 0 or tries >= 4:
                        break
        if holder in running and holder not in chosen and holder not in existing_u:
            tries = 0
            for cv, tv in newer_d(holder):
                ok = True
                for d2, r2 in (st.needs(holder, cv) or ()):
                    if d2 not in trial:
                        continue
                    if d2 in moved or d2 == holder:
                        dv = cv if d2 == holder else trial.get(d2)
                    else:
                        dv = trial.get(d2)
                    if not st.holds(d2, dv, r2):
                        ok = False
                        break
                if ok:
                    nc = dict(chosen)
                    nc[holder] = (cv, tv)
                    search(nc)
                    tries += 1
                    if budget[0] <= 0 or tries >= 4:
                        break

    for cv, tv in targets:
        if _slots_of(st, None, None, None, base_grouped, base_plain, {key: (cv, tv)}) > slots:
            continue
        search({key: (cv, tv)})
        if best[0] is not None:
            break
    if best[0] is None:
        return None
    out = [{"deployment_id": dep_id, "ecosystem": k[0], "package": k[1], "version": tv,
            "_v": cv}
           for k, (cv, tv) in best[0][2].items()]
    out.sort(key=lambda u: (u["ecosystem"], u["package"]))
    return out


def compute_plan(st, day, slots):
    """Starting policy of stage 4: stage 3's policy, leaving off every open exposure accepted
    on the plan's day."""
    released = {}
    for key, pairs in st.releases.items():
        yanked = st.yanks.get(key, ())
        released[key] = [(c, v) for c, v in pairs if c not in yanked]
    st.released_sorted = released
    rows = st.rows_at(day, None)
    cands = []
    info = {}
    for (dep_id, aid), row in rows.items():
        crit, wins = st.config_at(dep_id, day)
        if day % 7 not in wins or st.is_frozen(dep_id, day):
            continue
        adv = st.advisories[aid]
        key = (adv["ecosystem"], adv["package"])
        running_text = row["version"]
        if not isinstance(running_text, str):
            raise RuntimeError("bad running %r row %r" % (running_text, row))
        running_c = parse_version(running_text, adv["ecosystem"])
        ar = st.adv_ranges[aid]
        targets = []
        for canon, ver in released.get(key, ()):
            if ver_gt(canon, running_c) and not in_ranges(canon, ar):
                targets.append((canon, ver))
        if not targets:
            continue
        if row["accepted_until"] is not None:
            continue
        exploited = row["exploited"]
        weight = crit * adv["severity"] * (10 if exploited else 1) * (5 if day > row["fix_by"] else 1)
        cands.append((-weight, dep_id, aid, key))
        info[(dep_id, aid)] = (targets, key, aid)
    cands.sort(key=lambda c: (c[0], c[1], c[2]))
    list_items = [(dep_id, aid) for _, dep_id, aid, _ in cands]
    sc_running = {}

    def running_of(dep_id):
        got = sc_running.get(dep_id)
        if got is None:
            got = {}
            run = st.running_at(dep_id, (day, float("inf")))
            for k, v in (run or {}).items():
                got[k] = v if isinstance(v, Version) else parse_version(v, k[0])
            sc_running[dep_id] = got
        return got

    req_cache = {}
    upgrades = []
    done = set()

    def mk(dep_id, key, canon, text):
        return {"deployment_id": dep_id, "ecosystem": key[0], "package": key[1],
                "version": text, "_v": canon}

    while True:
        added = False
        if plan_cost(st, upgrades) < slots:
            for dep_id, aid in list_items:
                key = info[(dep_id, aid)][1]
                if (dep_id, key) in done:
                    continue
                running = running_of(dep_id)
                for canon, text in info[(dep_id, aid)][0]:
                    u = mk(dep_id, key, canon, text)
                    if plan_cost(st, upgrades + [u]) > slots:
                        break
                    if rule3_ok(st, dep_id, running, upgrades + [u], req_cache):
                        upgrades = upgrades + [u]
                        done.add((dep_id, key))
                        added = True
                        break
                if added:
                    break
        if added:
            continue
        if plan_cost(st, upgrades) < slots:
            for dep_id, aid in list_items:
                key = info[(dep_id, aid)][1]
                if (dep_id, key) in done:
                    continue
                running = running_of(dep_id)
                tar = info[(dep_id, aid)][0]
                aid2 = info[(dep_id, aid)][2]
                extra = closing_set(st, upgrades, slots, done, dep_id, tar, key, running,
                                    st.adv_ranges_for(aid2, day) if hasattr(st, "adv_ranges_for") else st.adv_ranges.get(aid2, ()))
                if extra:
                    upgrades = upgrades + extra
                    for u in extra:
                        done.add((u["deployment_id"], (u["ecosystem"], u["package"])))
                    added = True
                    break
        if not added:
            break
    out = []
    for u in upgrades:
        out.append({"deployment_id": u["deployment_id"], "ecosystem": u["ecosystem"],
                    "package": u["package"], "version": u["version"]})
    out.sort(key=lambda u: (u["deployment_id"], u["ecosystem"], u["package"]))
    return out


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
    server_version = "Exposure/3.0"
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
            _t0 = time.monotonic()
            status, payload = self.route(method, path, query, raw)
            if os.environ.get("EXPOSURE_SLOW") and time.monotonic() - _t0 > float(os.environ["EXPOSURE_SLOW"]):
                sys.stderr.write("SLOW %.3fs %s %s\n" % (time.monotonic() - _t0, method, path))
            if isinstance(payload, tuple) and payload and payload[0] == "__html__":
                self.send_html(status, payload[1])
            else:
                self.send_json(status, payload)
        except ApiError as e:
            if os.environ.get("EXPOSURE_DEBUG") and e.code == "validation_failed":
                traceback.print_exc()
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
            elif len(segs) == 3 and segs[0] == "advisories" and segs[2] == "amendments" and method == "POST":
                route, params["advisory_id"] = "amendments", segs[1]
            elif len(segs) == 3 and segs[0] == "advisories" and segs[2] == "withdrawal" and method == "POST":
                route, params["advisory_id"] = "withdrawal", segs[1]
            elif segs == ["acceptances"] and method == "POST":
                route = "acceptances"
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
                "amendments": ("feed",), "withdrawal": ("feed",),
                "acceptances": ("team", "ops"),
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
            if route == "acceptances" and caller["role"] == "team":
                pass  # deployment id in the body is checked after the body (below)

            self._cur_route = route
            kind = {"tokens": "tokens", "releases": "releases", "advisories": "advisories",
                    "yanks": "yanks", "freezes": "freezes", "exploited": "day",
                    "scans": "scans", "changes": "changes", "plans": "plans",
                    "amendments": "amendments", "withdrawal": "day",
                    "acceptances": "acceptances"}.get(route)
            if kind:
                body = self.validate(kind, body)

            if route == "exposures":
                return self.get_exposures(caller, query)
            if route == "summary":
                return self.get_summary(query)
            if route == "deployment_get":
                as_of = self.parse_as_of(query)
                return 200, {"deployment": self.deployment_record(
                    params["dep"]["deployment_id"], as_of=as_of)}
            if route == "advisory_get":
                if query:
                    raise ApiError(422, "validation_failed", "unknown query parameter")
                return 200, self.adv_record(params["adv"])

            if route == "amendments" and "ranges" in body:
                adv = params["adv"]
                rngs = body["ranges"]
                if not isinstance(rngs, list) or not (1 <= len(rngs) <= 10):
                    raise ApiError(422, "validation_failed")
                out_ranges = []
                for r in rngs:
                    check_obj(r, ("introduced", "fixed"))
                    i, f = r["introduced"], r["fixed"]
                    iv = fv = None
                    if i is not None:
                        iv = parse_version(i, adv["ecosystem"])
                    if f is not None:
                        fv = parse_version(f, adv["ecosystem"])
                    if iv is not None and fv is not None and not ver_lt(iv, fv):
                        raise ApiError(422, "validation_failed", "introduced not older than fixed")
                    out_ranges.append({"introduced": i, "fixed": f})
                body["ranges"] = out_ranges
            if route == "exploited" and "since" in body:
                adv = params["adv"]
                sv = body["since"]
                if not is_int(sv) or sv < 0 or sv > body["day"]:
                    raise ApiError(422, "validation_failed", "bad since")
            if route in ("freezes", "acceptances") and caller["role"] == "team":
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

            s = store.s
            if route == "scans":
                if body["day"] < s.day - 14 or body["day"] < s.import_floor_scan:
                    raise ApiError(409, "stale_time", "day is stale")
            elif body["day"] < s.day:
                raise ApiError(409, "stale_time", "day is stale")

            prep = self.check_preconditions(route, caller, params, body)
            saved = store.s.begin_change(body["day"] if body is not None else None)
            store.db.execute("BEGIN IMMEDIATE")
            try:
                if body["day"] > s.day:
                    # record the knowledge boundaries this request's day implies before it
                    # mints its own moment
                    s.record_boundary(body["day"])
                    s._boundary_done = body["day"]
                status, payload = self.dispatch_state(route, caller, params, body)
                text = json.dumps(payload, separators=(",", ":")) if payload is not None else None
                store.s.idem.put(scope, key, path, canon, status, text)
                store.db.execute("COMMIT")
                store.s._boundary_done = None
            except ApiError:
                store.rollback_cheap(saved)
                raise
            except Exception:
                store.rollback()
                raise
            return status, (json.loads(text) if text is not None else None)

    def check_preconditions(self, route, caller, params, body):
        """Conflict checks that depend only on committed state, done before the transaction
        opens so a refusal costs no write and no rollback."""
        s = self.store.s
        if route in ("amendments", "withdrawal"):
            adv = params["adv"]
            if adv["withdrawn_day"] is not None:
                raise ApiError(409, "withdrawn", "advisory withdrawn")
        elif route == "exploited":
            adv = params["adv"]
            if adv["withdrawn_day"] is not None:
                raise ApiError(409, "withdrawn", "advisory withdrawn")
            if adv["exploited_day"] is not None:
                raise ApiError(409, "already_exploited", "already exploited")
            if body.get("since", body["day"]) < adv["published_day"]:
                raise ApiError(409, "before_publication", "since before publication")
        elif route == "acceptances":
            rec = s.now.get((body["deployment_id"], body["advisory_id"]))
            if rec is None or s.advisories.get(body["advisory_id"]) is None:
                raise ApiError(409, "not_exposed", "no open exposure")
        elif route == "tokens":
            if body["role"] == "team" and body["team_id"] not in s.teams:
                raise ApiError(404, "not_found", "unknown team")
            if body["token"] in s.tokens or body["token"] in s.used:
                raise ApiError(409, "token_taken", "token taken")
        elif route == "releases":
            key = (body["ecosystem"], body["package"])
            canon = parse_version(body["version"], body["ecosystem"])
            if any(ver_same(canon, c) for c, _ in s.releases.get(key, ())):
                raise ApiError(409, "already_released", "already released")
        elif route == "yanks":
            key = (body["ecosystem"], body["package"])
            canon = parse_version(body["version"], body["ecosystem"])
            rel = s.releases.get(key, ())
            if not any(ver_same(canon, c) for c, _ in rel):
                raise ApiError(409, "unknown_release", "unknown release")
            if canon in s.yanks.get(key, ()):
                raise ApiError(409, "already_yanked", "already yanked")
        elif route == "advisories":
            if body["advisory_id"] in s.advisories:
                raise ApiError(409, "already_exists", "advisory exists")
        elif route == "scans":
            for p in body["packages"]:
                key = (p["ecosystem"], p["package"])
                canon = parse_version(p["version"], p["ecosystem"])
                if not any(ver_same(canon, c) for c in s.release_set.get(key, ())):
                    raise ApiError(409, "unknown_release", "unknown release")
        elif route == "plans":
            if body["day"] in s.plans:
                raise ApiError(409, "already_planned", "already planned")
        return None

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
            if body is None or not isinstance(body, dict):
                raise ApiError(422, "validation_failed")
            keys = set(body)
            optional = ("since",) if self._cur_route == "exploited" else ()
            if "day" not in keys or not keys <= {"day"} | set(optional):
                raise ApiError(422, "validation_failed")
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed", "bad day")
            out = {"day": body["day"]}
            if "since" in keys:
                out["since"] = body["since"]
            return out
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
                    not keys <= {"package", "version", "day", "ecosystem", "requires"}:
                raise ApiError(422, "validation_failed")
            if not is_str(body["package"]) or not PACKAGE_RE.fullmatch(body["package"]):
                raise ApiError(422, "validation_failed")
            eco = parse_ecosystem(body.get("ecosystem"))
            parse_version(body["version"], eco)
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            reqs = body.get("requires", [])
            if not isinstance(reqs, list) or len(reqs) > 10:
                raise ApiError(422, "validation_failed", "bad requires")
            out_reqs = []
            seen = set()
            for q in reqs:
                check_obj(q, ("package", "range"))
                if not is_str(q["package"]) or not PACKAGE_RE.fullmatch(q["package"]):
                    raise ApiError(422, "validation_failed", "bad required package")
                if q["package"] == body["package"] or q["package"] in seen:
                    raise ApiError(422, "validation_failed", "bad required package")
                seen.add(q["package"])
                rng = q["range"]
                check_obj(rng, ("introduced", "fixed"))
                i, f = rng["introduced"], rng["fixed"]
                iv = parse_version(i, eco) if i is not None else None
                fv = parse_version(f, eco) if f is not None else None
                if iv is not None and fv is not None and not ver_lt(iv, fv):
                    raise ApiError(422, "validation_failed", "introduced not older than fixed")
                out_reqs.append({"package": q["package"],
                                 "range": {"introduced": i, "fixed": f}})
            return {"ecosystem": eco, "package": body["package"], "version": body["version"],
                    "day": body["day"], "requires": out_reqs}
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
        if kind == "amendments":
            if not isinstance(body, dict):
                raise ApiError(422, "validation_failed")
            keys = set(body)
            if "day" not in keys or not keys <= {"day", "ranges", "severity"} or \
                    not ("ranges" in keys or "severity" in keys):
                raise ApiError(422, "validation_failed")
            if not is_int(body["day"]) or body["day"] < 0:
                raise ApiError(422, "validation_failed")
            out = {"day": body["day"]}
            if "ranges" in keys:
                out["ranges"] = body["ranges"]
            if "severity" in keys:
                sv = body["severity"]
                if not is_int(sv) or not (0 <= sv <= 100):
                    raise ApiError(422, "validation_failed")
                out["severity"] = sv
            return out
        if kind == "acceptances":
            check_obj(body, ("deployment_id", "advisory_id", "until", "day"))
            if not is_str(body["deployment_id"]) or not ID_RE.fullmatch(body["deployment_id"]):
                raise ApiError(422, "validation_failed")
            if not is_str(body["advisory_id"]) or not ID_RE.fullmatch(body["advisory_id"]):
                raise ApiError(422, "validation_failed")
            for f in ("until", "day"):
                if not is_int(body[f]) or body[f] < 0:
                    raise ApiError(422, "validation_failed")
            if body["until"] < body["day"]:
                raise ApiError(422, "validation_failed")
            return {"deployment_id": body["deployment_id"], "advisory_id": body["advisory_id"],
                    "until": body["until"], "day": body["day"]}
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
            return self.do_exploited(params["adv"], body)
        if route == "scans":
            return self.do_scan(params["dep"], body)
        if route == "changes":
            return self.do_change(params["dep"], body)
        if route == "plans":
            return self.do_plan(body)
        if route == "amendments":
            return self.do_amend(params["adv"], body)
        if route == "withdrawal":
            return self.do_withdraw(params["adv"], body["day"])
        if route == "acceptances":
            return self.do_accept(body)
        raise ApiError(404, "not_found")

    def bump_day(self, s, db, day):
        """`day` is about to be accepted (200/201): raise the highest accepted day, recording
        the knowledge boundaries this implies."""
        if day > s.day:
            if not getattr(s, "_boundary_done", None) == day:
                s.record_boundary(day)
            db.execute("INSERT OR REPLACE INTO meta(k, v) VALUES ('day', ?)", (str(day),))
            for k, (bd, bs) in s.boundary.items():
                db.execute("INSERT OR REPLACE INTO known_boundaries(k, day, seq) VALUES (?,?,?)",
                           (k, bd, bs))
            s.day = day

    def accept_rows(self, s, rows):
        for dep_id, aid in sorted(rows):
            s.recompute_dep(dep_id)

    def do_amend(self, adv, body):
        store = self.store
        s, db = store.s, store.db
        aid = adv["advisory_id"]
        if adv["withdrawn_day"] is not None:
            raise ApiError(409, "withdrawn", "advisory withdrawn")
        day = body["day"]
        ranges = body.get("ranges", adv["ranges"])
        severity = body.get("severity", adv["severity"])
        seq = s.next_seq()
        db.execute("INSERT INTO adv_revisions(advisory_id, day, seq, ranges, severity) VALUES (?,?,?,?,?)",
                   (aid, day, seq, json.dumps(ranges), severity))
        db.execute("UPDATE advisories SET ranges=?, severity=?, amended_day=?, amended_seq=? WHERE advisory_id=?",
                   (json.dumps(ranges), severity, day, seq, aid))
        s.record_event(seq, day, "amend", None, aid)
        adv["ranges"], adv["severity"] = ranges, severity
        adv["amended_day"], adv["amended_seq"] = day, seq
        s.adv_ranges[aid] = compiled_ranges(ranges, adv["ecosystem"])
        s.rev_hist.setdefault(aid, {})[(day, seq)] = (ranges, severity)
        self.after_advisory_change(s, aid)
        self.bump_day(s, db, day)
        return 200, self.adv_record(adv)

    def do_withdraw(self, adv, day):
        store = self.store
        s, db = store.s, store.db
        aid = adv["advisory_id"]
        if adv["withdrawn_day"] is not None:
            raise ApiError(409, "withdrawn", "advisory withdrawn")
        seq = s.next_seq()
        db.execute("UPDATE advisories SET withdrawn_day=?, withdrawn_seq=? WHERE advisory_id=?",
                   (day, seq, aid))
        s.record_event(seq, day, "withdraw", None, aid)
        adv["withdrawn_day"], adv["withdrawn_seq"] = day, seq
        self.after_advisory_change(s, aid)
        self.bump_day(s, db, day)
        return 200, self.adv_record(adv)

    def adv_record(self, adv):
        out = dict(adv)
        out.pop("pub_seq", None)
        out.pop("amended_seq", None)
        out.pop("withdrawn_seq", None)
        return {"advisory": out}

    def after_advisory_change(self, s, aid):
        """Recompute every deployment that ever ran (or runs, on any scan) the advisory's
        package; write its open exposures now."""
        adv = s.advisories[aid]
        key = (adv["ecosystem"], adv["package"])
        # the advisory's moments: publication and every amendment/withdrawal
        rh = s.rev_hist.setdefault(aid, {})
        row = self.store.db.execute("SELECT ranges, severity FROM adv_revisions WHERE advisory_id=? AND seq=?",
                                    (aid, adv["pub_seq"])).fetchone()
        if row is not None:
            rh[(adv["published_day"], adv["pub_seq"])] = (json.loads(row["ranges"]), row["severity"])
        elif (adv["published_day"], adv["pub_seq"]) not in rh:
            rh[(adv["published_day"], adv["pub_seq"])] = (adv["ranges"], adv["severity"])
        if adv["amended_seq"] is not None:
            rh[(adv["amended_day"], adv["amended_seq"])] = (adv["ranges"], adv["severity"])
        s._adv_events.pop(aid, None)
        moment = None
        if adv["withdrawn_seq"] is not None and adv["withdrawn_day"] is not None:
            moment = (adv["withdrawn_day"], adv["withdrawn_seq"])
        elif adv["amended_seq"] is not None:
            moment = (adv["amended_day"], adv["amended_seq"])
        elif adv["pub_seq"] is not None:
            moment = (adv["published_day"], adv["pub_seq"])
        if moment is None:
            return
        for dep_id in list(s._dep_by_pkg.get(key, ())):
            last = s._last_moment.get(dep_id)
            if last is not None and last <= moment:
                s._advance(dep_id, moment[0], moment[1], "adv", aid)
            else:
                s.recompute_dep(dep_id)
        self.persist_exposures(s, None, full=True)

    def do_exploited(self, adv, body):
        store = self.store
        s, db = store.s, store.db
        day = body["day"]
        if adv["withdrawn_day"] is not None:
            raise ApiError(409, "withdrawn", "advisory withdrawn")
        if adv["exploited_day"] is not None:
            raise ApiError(409, "already_exploited", "already exploited")
        since = body.get("since", day)
        if since < adv["published_day"]:
            raise ApiError(409, "before_publication", "since before publication")
        seq = s.next_seq()
        db.execute("UPDATE advisories SET exploited_day=? WHERE advisory_id=?",
                   (since, adv["advisory_id"]))
        s.record_event(seq, day, "exploit", None, adv["advisory_id"])
        adv["exploited_day"] = since
        s.exploit_set_seq[adv["advisory_id"]] = seq
        self.bump_day(s, db, day)
        return 200, self.adv_record(adv)

    def do_accept(self, body):
        store = self.store
        s, db = store.s, store.db
        dep_id, aid, day = body["deployment_id"], body["advisory_id"], body["day"]
        rec = s.now.get((dep_id, aid))
        if rec is None or s.advisories.get(aid) is None:
            raise ApiError(409, "not_exposed", "no open exposure")
        seq = s.next_seq()
        db.execute("INSERT INTO acceptances(deployment_id, advisory_id, from_day, until_day, day, seq) VALUES (?,?,?,?,?,?)",
                   (dep_id, aid, day, body["until"], day, seq))
        s.acceptances.setdefault((dep_id, aid), []).append((day, body["until"], day, seq))
        self.bump_day(s, db, day)
        return 201, {"acceptance": {"deployment_id": dep_id, "advisory_id": aid,
                                    "from": day, "until": body["until"]}}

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
        self.bump_day(s, db, day)
        return 200, payload

    def do_release(self, body):
        store = self.store
        s, db = store.s, store.db
        eco, pkg, ver, day = body["ecosystem"], body["package"], body["version"], body["day"]
        canon = parse_version(ver, eco)
        key = (eco, pkg)
        if any(ver_same(canon, c) for c in s.release_set.get(key, ())):
            raise ApiError(409, "already_released", "already released")
        reqs = body["requires"]
        db.execute("INSERT INTO releases(ecosystem, package, version, day, requires) VALUES (?,?,?,?,?)",
                   (eco, pkg, ver, day, json.dumps(reqs)))
        pairs = s.releases.setdefault(key, [])
        pairs.append((canon, ver))
        pairs.sort(key=lambda pair: _VCMP_KEY(pair[0]))
        s.release_set.setdefault(key, []).append(canon)
        if reqs:
            s.req_map.setdefault(key, {})[canon] = [
                ((eco, q["package"]), q["range"]) for q in reqs]
        self.bump_day(s, db, day)
        return 201, {"release": {"ecosystem": eco, "package": pkg, "version": ver, "day": day,
                                 "requires": reqs}}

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
        self.bump_day(s, db, day)
        return 200, {"yank": {"ecosystem": eco, "package": pkg, "version": released_text,
                              "day": day}}

    def do_freeze(self, body):
        store = self.store
        s, db = store.s, store.db
        dep_id, frm, until, day = body["deployment_id"], body["from"], body["until"], body["day"]
        db.execute("INSERT INTO freezes(deployment_id, from_day, until_day, day) VALUES (?,?,?,?)",
                   (dep_id, frm, until, day))
        s.freezes.setdefault(dep_id, []).append((frm, until))
        self.bump_day(s, db, day)
        return 201, {"freeze": {"deployment_id": dep_id, "from": frm, "until": until, "day": day}}

    def do_advisory(self, body):
        store = self.store
        s, db = store.s, store.db
        aid = body["advisory_id"]
        if aid in s.advisories:
            raise ApiError(409, "already_exists", "advisory exists")
        seq = s.next_seq()
        db.execute("INSERT INTO advisories(advisory_id, ecosystem, package, ranges, severity, likelihood, published_day, exploited_day, amended_day, withdrawn_day, pub_seq, amended_seq, withdrawn_seq) VALUES (?,?,?,?,?,?,?,NULL,NULL,NULL,?,NULL,NULL)",
                   (aid, body["ecosystem"], body["package"], json.dumps(body["ranges"]),
                    body["severity"], body["likelihood"], body["day"], seq))
        adv = {"advisory_id": aid, "ecosystem": body["ecosystem"], "package": body["package"],
               "ranges": body["ranges"], "severity": body["severity"],
               "likelihood": body["likelihood"], "published_day": body["day"],
               "exploited_day": None, "amended_day": None, "withdrawn_day": None,
               "pub_seq": seq, "amended_seq": None, "withdrawn_seq": None}
        db.execute("INSERT INTO adv_revisions(advisory_id, day, seq, ranges, severity) VALUES (?,?,?,?,?)",
                   (aid, body["day"], seq, json.dumps(body["ranges"]), body["severity"]))
        db.execute("INSERT INTO events(seq, day, kind, dep_id, adv_id) VALUES (?,?,?,?,?)",
                   (seq, body["day"], "advisory", None, aid))
        s.record_event(seq, body["day"], "advisory", None, aid)
        s.advisories[aid] = adv
        s.adv_by_pkg.setdefault((adv["ecosystem"], adv["package"]), []).append(aid)
        s.adv_ranges[aid] = compiled_ranges(adv["ranges"], adv["ecosystem"])
        s.revisions[aid] = []
        self.after_advisory_change(s, aid)
        self.bump_day(s, db, body["day"])
        return 201, self.adv_record(adv)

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
        seq = s.next_seq()
        db.execute("INSERT INTO events(seq, day, kind, dep_id, adv_id) VALUES (?,?,?,?,?)",
                   (seq, day, "scan", dep_id, None))
        s.record_event(seq, day, "scan", dep_id, None)
        running = {(p["ecosystem"], p["package"]): p["version"] for p in pkgs}
        old_scans = s.scan_hist.get(dep_id) or []
        earliest = min(((h[0], h[1]) for h in old_scans), default=None)
        s.scan_hist.setdefault(dep_id, []).append((day, seq, dict(running)))
        s.scan_hist[dep_id].sort(key=lambda h: (h[0], h[1]))
        last = s._last_moment.get(dep_id)
        if earliest is not None and (day, seq) < earliest:
            # a late scan dated before every scan so far: it rewrites the days it covers
            s.apply_late_scan(dep_id, dict(running), day, seq, None)
        elif last is None or last < (day, seq):
            # the new scan is the latest moment: apply it incrementally
            for key in s._all_dep_keys.get(dep_id, ()):
                s._dep_by_pkg.setdefault(key, set()).discard(dep_id)
            s._all_dep_keys[dep_id] = {k for _, _, run in s.scan_hist[dep_id] for k in run}
            for key in s._all_dep_keys[dep_id]:
                s._dep_by_pkg.setdefault(key, set()).add(dep_id)
            s._advance(dep_id, day, seq, "scan", dict(running))
        else:
            s.recompute_dep(dep_id)
        self.persist_exposures(s, dep_id)
        self.bump_day(s, db, day)
        return 200, {"deployment": self.deployment_record(dep_id)}

    def persist_exposures(self, s, dep_id, full=False):
        """Mirror the open exposures now into the exposures table (an informational snapshot;
        reads are computed from the history of moments)."""
        db = self.store.db
        rows = s.rows_at(s.day, None)
        if full:
            db.execute("DELETE FROM exposures")
            targets = list(rows.items())
        else:
            db.execute("DELETE FROM exposures WHERE deployment_id=?", (dep_id,))
            targets = [(k, r) for k, r in rows.items() if k[0] == dep_id]
        for (d, a), row in targets:
            db.execute("INSERT OR REPLACE INTO exposures VALUES (?,?,?,?,?,?,?,?)",
                       (d, a, row["package"], row["ecosystem"], row["version"],
                        row["opened_day"], row["fix_by"], 0))

    def do_change(self, dep, body):
        store = self.store
        s, db = store.s, store.db
        dep_id, day = dep["deployment_id"], body["day"]
        crit, wins = body.get("criticality"), body.get("windows")
        cur = db.execute(
            "INSERT INTO changes(deployment_id, day, criticality, windows) VALUES (?,?,?,?)",
            (dep_id, day, crit, json.dumps(wins) if wins is not None else None))
        cseq = cur.lastrowid
        s.changes.setdefault(dep_id, []).append((day, crit, wins))
        self.bump_day(s, db, day)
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
        self.bump_day(s, db, day)
        return 201, {"plan": {"day": day, "slots": slots, "upgrades": upgrades}}

    def deployment_record(self, dep_id, at_day=None, as_of=None):
        s = self.store.s
        dep = s.deps[dep_id]
        if as_of is not None:
            crit, wins = s.config_at(dep_id, as_of)
            at = (as_of, float("inf"))
            run = s.running_at(dep_id, at) or {}
            last = None
            for d, sq, _ in s.scan_hist.get(dep_id, ()):
                if d <= as_of and (last is None or d > last):
                    last = d
            pkgs = [{"ecosystem": eco, "package": p, "version": v}
                    for (eco, p), v in sorted(run.items())]
            return {"deployment_id": dep_id, "team_id": dep["team_id"], "criticality": crit,
                    "windows": list(wins), "packages": pkgs, "last_scan_day": last}
        crit, wins = s.config_at(dep_id, s.day if at_day is None else at_day)
        hist = s.scan_hist.get(dep_id) or ()
        if hist:
            # the scan with the highest day and, among those, the highest sequence
            best = max(hist, key=lambda h: (h[0], h[1]))
            run = best[2]
            pkgs = [{"ecosystem": eco, "package": p, "version": v}
                    for (eco, p), v in sorted(run.items())]
            last = max(h[0] for h in hist)
        else:
            pkgs = []
            last = None
        return {"deployment_id": dep_id, "team_id": dep["team_id"], "criticality": crit,
                "windows": list(wins), "packages": pkgs, "last_scan_day": last}

    def parse_as_of(self, query):
        s = self.store.s
        if "as_of" not in query:
            return None
        vals = query["as_of"]
        if len(vals) != 1 or not DAY_RE.fullmatch(vals[0]):
            raise ApiError(422, "validation_failed", "bad as_of")
        v = int(vals[0])
        if v > s.day or v < s.import_floor:
            raise ApiError(422, "validation_failed", "bad as_of")
        return v

    def parse_known(self, query, as_of):
        if "known" not in query:
            return None
        if as_of is None:
            raise ApiError(422, "validation_failed", "known without as_of")
        vals = query["known"]
        if len(vals) != 1 or not DAY_RE.fullmatch(vals[0]):
            raise ApiError(422, "validation_failed", "bad known")
        v = int(vals[0])
        if v < as_of or v > self.store.s.day or v < self.store.s.import_floor:
            raise ApiError(422, "validation_failed", "bad known")
        return v

    def get_exposures(self, caller, query):
        s = self.store.s
        for k in query:
            if k not in ("deployment_id", "limit", "after", "ecosystem", "as_of", "known"):
                raise ApiError(422, "validation_failed", "unknown query parameter")
        deps = s.deps
        # order of checks: deployment_id, ecosystem, limit, after (stage 1/2: ids first, then
        # query params), as_of, known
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
        as_of = self.parse_as_of(query)
        known = self.parse_known(query, as_of)
        day = s.day if as_of is None else as_of
        rows = s.rows_at(day, known)
        chosen = []
        for (dep_id, aid), row in rows.items():
            if caller["role"] == "team" and deps[dep_id]["team_id"] != caller["team_id"]:
                continue
            if dep_filter is not None and dep_id != dep_filter:
                continue
            if eco_filter is not None and row["ecosystem"] != eco_filter:
                continue
            if after is not None and (dep_id, aid) <= after:
                continue
            chosen.append((dep_id, aid, row))
        chosen.sort(key=lambda x: (x[0], x[1]))
        has_more = len(chosen) > limit
        return 200, {"exposures": [r for _, _, r in chosen[:limit]], "has_more": has_more}

    def get_summary(self, query):
        for k in query:
            if k not in ("as_of", "known"):
                raise ApiError(422, "validation_failed", "unknown query parameter")
        as_of = self.parse_as_of(query)
        known = self.parse_known(query, as_of)
        s = self.store.s
        day = s.day if as_of is None else as_of
        rows = s.rows_at(day, known)
        advs = s.advisories
        open_count = overdue = exploited_open = risk = 0
        for (dep_id, aid), row in rows.items():
            adv = advs[aid]
            crit, _ = s.config_at(dep_id, day)
            sev = s.sev_on(aid, day, None if known is None else s.knew_limit(known))
            expl_now = row["exploited"]
            late = row["overdue"]
            open_count += 1
            overdue += 1 if late else 0
            exploited_open += 1 if expl_now else 0
            if row["accepted_until"] is None:
                risk += crit * sev * (10 if expl_now else 1) * (5 if late else 1)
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
                for t in ALL_TABLES:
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
            store.s.import_floor = 0
            store.s.import_floor_scan = 0
        return 204, None

    def get_export(self):
        store = self.store
        doc = {"format": "exposure-export", "version": EXPORT_VERSION}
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
                doc.get("version") not in (1, 2, 3, EXPORT_VERSION):
            raise ApiError(422, "validation_failed", "not an export")
        version = doc["version"]
        checksum = doc.get("checksum")
        # the checksum covers the document without itself (what get_export hashes)
        canonical = json.dumps({k: v for k, v in doc.items() if k != "checksum"},
                               sort_keys=True, separators=(",", ":"))
        if not isinstance(checksum, str) or \
                hashlib.sha256(canonical.encode()).hexdigest() != checksum:
            raise ApiError(422, "validation_failed", "checksum mismatch")
        from_old = False
        try:
            if version == 1:
                if set(doc) != set(V1_TABLES) | {"format", "version", "checksum"}:
                    raise ApiError(422, "validation_failed", "not an export")
                from_v1 = True
                doc = upgrade_v1_export(doc)
                doc["version"] = 2
                version = 2
            if version == 2:
                if set(doc) != set(V2_COLUMNS) | {"format", "version", "checksum"}:
                    raise ApiError(422, "validation_failed", "not an export")
                maxday = 0
                for t, c in V2_COLUMNS.items():
                    if not isinstance(doc[t], list):
                        raise ApiError(422, "validation_failed", "bad table")
                    for r in doc[t]:
                        if not isinstance(r, dict) or set(r) != set(c):
                            raise ApiError(422, "validation_failed", "bad row")
                        for cc in c:
                            v = r[cc]
                            if not isinstance(v, (str, int, type(None))) or isinstance(v, bool):
                                raise ApiError(422, "validation_failed", "bad value")
                        for dk in ("day", "opened_day", "published_day"):
                            if dk in r and is_int(r[dk]):
                                maxday = max(maxday, r[dk])
                for r in doc.get("meta", []):
                    if isinstance(r, dict) and r.get("k") == "day" and is_int(int(r["v"])) if                             isinstance(r, dict) and isinstance(r.get("v"), str) and r["v"].isdigit() else False:
                        maxday = max(maxday, int(r["v"]))
                doc = fill_v2_events(doc)
                from_old = True
                version = 3
            if version == 3:
                stage3_cols = {t: c for t, c in COLUMNS.items() if t not in ("adv_revisions", "acceptances", "known_boundaries")}
                stage3_cols["advisories"] = ("advisory_id", "ecosystem", "package", "ranges", "severity",
                    "likelihood", "published_day", "exploited_day")
                stage3_cols["events"] = ("seq", "day", "kind", "dep_id", "adv_id")
                allowed = set(stage3_cols) | {"format", "version", "checksum"}
                if set(doc) != allowed:
                    raise ApiError(422, "validation_failed", "not an export")
                if set(doc) != set(stage3_cols) | {"format", "version", "checksum"}:
                    raise ApiError(422, "validation_failed", "not an export")
                doc = upgrade_v3_export(doc, stage3_cols)
                version = 4
            if version == EXPORT_VERSION:
                if set(doc) != set(COLUMNS) | {"format", "version", "checksum"}:
                    raise ApiError(422, "validation_failed", "not an export")
                for t, c in COLUMNS.items():
                    if t not in doc or not isinstance(doc[t], list):
                        raise ApiError(422, "validation_failed", "bad table")
                    for r in doc[t]:
                        if not isinstance(r, dict) or set(r) != set(c):
                            raise ApiError(422, "validation_failed", "bad row")
                        if not all(isinstance(r[cc], (str, int, type(None))) and
                                   not isinstance(r[cc], bool) for cc in c):
                            raise ApiError(422, "validation_failed", "bad value")
                maxday = 0
                for t in ("releases", "advisories", "scans", "changes"):
                    dk = "day" if t != "advisories" else "published_day"
                    for r in doc[t]:
                        if is_int(r[dk]):
                            maxday = max(maxday, r[dk])
                for r in doc["acceptances"]:
                    maxday = max(maxday, r["day"], r["from_day"], r["until_day"])
                for r in doc["adv_revisions"]:
                    maxday = max(maxday, r["day"])
                for r in doc["advisories"]:
                    for dk in ("amended_day", "withdrawn_day", "exploited_day"):
                        if is_int(r[dk]):
                            maxday = max(maxday, r[dk])
                for r in doc["meta"]:
                    if r["k"] == "day" and isinstance(r["v"], str) and r["v"].isdigit():
                        maxday = max(maxday, int(r["v"]))
                if from_old:
                    doc["meta"] = [r for r in doc["meta"] if r["k"] != "import_floor"] + \
                        [{"k": "import_floor", "v": str(maxday)}]
            with store.lock:
                db = store.db
                db.execute("BEGIN IMMEDIATE")
                try:
                    for t in ALL_TABLES:
                        db.execute("DELETE FROM " + t)
                    for t, c in COLUMNS.items():
                        ph = ",".join("?" for _ in c)
                        sql = "INSERT INTO %s(%s) VALUES (%s)" % (t, ",".join(c), ph)
                        for r in doc[t]:
                            db.execute(sql, tuple(r[cc] for cc in c))
                    db.execute("COMMIT")
                except Exception:
                    db.execute("ROLLBACK")
                    raise
                store.load()
                fl = 0
                for r in doc["meta"]:
                    if r["k"] == "import_floor" and isinstance(r["v"], str) and r["v"].isdigit():
                        fl = max(fl, int(r["v"]))
                store.s.import_floor = fl
                store.s.import_floor_scan = fl
        except ApiError:
            raise
        except Exception:
            traceback.print_exc()
            raise ApiError(422, "validation_failed", "bad export")
        return 204, None


def upgrade_v3_export(doc, stage3_cols):
    """Stage-3 export -> stage-4 tables: advisories gain amended_day/withdrawn_day (null),
    publications get their sequence from the events table (advisory events), events gain a
    payload, and nothing was amended, withdrawn or accepted."""
    out = {t: doc[t] for t in doc if t not in ("format", "version", "checksum")}
    for t, c in stage3_cols.items():
        rows = out.get(t)
        if not isinstance(rows, list):
            raise ApiError(422, "validation_failed", "bad table")
        for r in rows:
            if not isinstance(r, dict) or set(r) != set(c):
                raise ApiError(422, "validation_failed", "bad row")
            if not all(isinstance(r[cc], (str, int, type(None))) and not isinstance(r[cc], bool)
                       for cc in c):
                raise ApiError(422, "validation_failed", "bad value")
    adv_ev = {}
    for e in out["events"]:
        if e["kind"] == "advisory" and e["adv_id"] is not None:
            adv_ev.setdefault(e["adv_id"], []).append(e["seq"])
    advisories = []
    for r in out["advisories"]:
        seqs = sorted(adv_ev.get(r["advisory_id"], []))
        pub_seq = seqs[-1] if seqs else 0
        advisories.append({**r, "amended_day": None, "withdrawn_day": None, "pub_seq": pub_seq,
                           "amended_seq": None, "withdrawn_seq": None})
    out["advisories"] = advisories
    events = []
    for e in out["events"]:
        events.append({**e, "payload": None})
    out["events"] = events
    out["adv_revisions"] = []
    out["acceptances"] = []
    out["known_boundaries"] = []
    return out


def fill_v2_events(doc):
    """Stage-2 export -> stage-3 tables: releases require nothing, exposures carry opened_seq,
    and the site events the stage-2 service did not record (advisories, scans) are rebuilt
    from its rows, ordered by their sequence numbers."""
    out = {t: doc[t] for t in doc if t not in ("format", "version", "checksum")}
    releases = []
    for r in doc["releases"]:
        if not is_str(r["version"]) or not is_str(r["ecosystem"]) or r["ecosystem"] not in ECOSYSTEMS:
            raise ApiError(422, "validation_failed", "bad v2 release")
        parse_version(r["version"], r["ecosystem"])
        releases.append({**r, "requires": "[]"})
    out["releases"] = releases
    for r in doc["scans"]:
        pkgs = json.loads(r["packages"]) if is_str(r["packages"]) else None
        if not isinstance(pkgs, list):
            raise ApiError(422, "validation_failed", "bad v2 scan")
        for p in pkgs:
            if not isinstance(p, dict) or set(p) != {"ecosystem", "package", "version"}:
                raise ApiError(422, "validation_failed", "bad v2 scan package")
            parse_version(p["version"], p["ecosystem"])
    for r in doc["advisories"]:
        if not is_str(r["ranges"]):
            raise ApiError(422, "validation_failed", "bad v2 advisory")
        try:
            compiled_ranges(json.loads(r["ranges"]), r["ecosystem"])
        except Exception:
            raise ApiError(422, "validation_failed", "bad v2 advisory")
    out["exposures"] = []
    for e in doc["exposures"]:
        out["exposures"].append(
            {"deployment_id": e["deployment_id"], "advisory_id": e["advisory_id"],
             "package": e["package"], "ecosystem": e["ecosystem"], "version": e["version"],
             "opened_day": e["opened_day"], "fix_by": e["fix_by"], "opened_seq": 0})
    max_seq = 0
    for t in ("scans", "changes"):
        for r in doc[t]:
            if is_int(r["seq"]):
                max_seq = max(max_seq, r["seq"])
    for r in doc["sqlite_sequence"]:
        if is_int(r["seq"]):
            max_seq = max(max_seq, r["seq"])
    seq = max_seq
    site = []
    for r in doc["advisories"]:
        seq += 1
        site.append((r["published_day"], seq, "advisory", None, r["advisory_id"]))
    for r in doc["scans"]:
        if is_int(r["seq"]):
            site.append((r["day"], r["seq"], "scan", r["deployment_id"], None))
    # scans keep their own seq; advisories get seqs after every stored scan seq, so within a
    # day the services's own scans sort before rebuilt advisories unless seqs say otherwise.
    site.sort(key=lambda x: (x[0], x[1]))
    events = []
    for day, sq, kind, dp, aid in site:
        events.append({"seq": sq, "day": day, "kind": kind, "dep_id": dp, "adv_id": aid})
    # ensure uniqueness of advisory seqs (they could coincide with a scan seq)
    used = {ev["seq"] for ev in events}
    seq = max(used or {0})
    for ev in events:
        if ev["kind"] == "advisory":
            seq += 1
            ev["seq"] = seq
    out["events"] = [{**e, "payload": None} for e in events]
    out["advisories"] = [{**r, "amended_day": None, "withdrawn_day": None, "pub_seq": 0,
                          "amended_seq": None, "withdrawn_seq": None}
                         for r in out["advisories"]]
    return out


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
                         "version": r["version"], "day": r["day"], "requires": "[]"})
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
                          "fix_by": r["fix_by"], "opened_seq": 0})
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

    out["events"] = []
    for t, cols in V2_COLUMNS.items():
        if t not in out:
            continue
        if not isinstance(out[t], list):
            raise ApiError(422, "validation_failed", "bad table")
        for r in out[t]:
            if not isinstance(r, dict) or set(r) != set(cols):
                raise ApiError(422, "validation_failed", "bad row")
            if not all(isinstance(r[c], (str, int, type(None))) and not isinstance(r[c], bool)
                       for c in cols):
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
