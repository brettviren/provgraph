"""!
@file store.py
@brief The provenance graph store: JSON records plus a sqlite index.

A store lives in a directory tree (the *root*), normally a DataLad dataset.
Its state is in ROOT/.provg/:

- records/{node,edge,note,type}/XX/ID.json :: the source of truth.  Records
  are written once and never changed, so they merge cleanly through git.
- index.sqlite :: a cache derived from the records (graph tables, full-text
  search, file hash cache).  It is rebuilt with `provg reindex` and kept out
  of git.

Kinds of record:

- node :: a set of files (paths and SHA-256) and/or an inline JSON value,
  with a type.  Its ID is a hash of (type, files, value), so producing the
  same content again gives the same node.  Title, summary and attrs are
  annotations: set at creation and changed later by notes.
- edge :: a transformation from input nodes to output nodes.  Its *recipe*
  hash covers type, kind, command, inputs, tool hashes, versions, env and
  params; each execution is a distinct edge with its own ID.
- note :: an annotation or event (set title/summary/attrs, purge) on a node
  or edge.
- type :: a named node or edge type with a description and optional file
  patterns used to recognize nodes.
"""

import datetime
import fnmatch
import getpass
import json
import os
import socket
import sqlite3
import subprocess
import uuid

from .hashing import Hasher, annex_key, canonical, content_digest, expand, sha256_json

## Version tag written in every record.
SCHEMA = "provg/1"

## Record kinds and their ID prefixes.
KINDS = {"node": "n-", "edge": "e-", "note": "a-", "type": "t-"}

## File extensions whose content is indexed for full-text search.
TEXT_EXT = {".md", ".txt", ".org", ".tex", ".json", ".jsonnet", ".libsonnet",
            ".toml", ".yaml", ".yml", ".csv", ".py", ".sh", ".rst", ".fcl",
            ".cfg", ".ini", ".log", ".smk", ".html"}

## Largest text file (bytes) indexed for full-text search.
TEXT_MAX = 256 * 1024

## Edge kinds.
EDGE_KINDS = ("command", "llm", "human", "structural", "other")

DDL = """
CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, kind TEXT, path TEXT);
CREATE TABLE IF NOT EXISTS nodes (
  id TEXT PRIMARY KEY, type TEXT, fileset TEXT, created TEXT, by TEXT,
  title TEXT, summary TEXT, attrs TEXT, value TEXT, nfiles INTEGER, size INTEGER);
CREATE INDEX IF NOT EXISTS nodes_type ON nodes(type);
CREATE INDEX IF NOT EXISTS nodes_fileset ON nodes(fileset);
CREATE TABLE IF NOT EXISTS node_files (
  node TEXT, path TEXT, sha256 TEXT, size INTEGER, external INTEGER, cdigest TEXT);
CREATE INDEX IF NOT EXISTS nf_node ON node_files(node);
CREATE INDEX IF NOT EXISTS nf_sha ON node_files(sha256);
CREATE INDEX IF NOT EXISTS nf_path ON node_files(path);
CREATE TABLE IF NOT EXISTS edges (
  id TEXT PRIMARY KEY, type TEXT, ekind TEXT, recipe TEXT, created TEXT,
  started TEXT, ended TEXT, by TEXT, agent TEXT, command TEXT, note TEXT,
  params TEXT, exit INTEGER);
CREATE INDEX IF NOT EXISTS edges_recipe ON edges(recipe);
CREATE INDEX IF NOT EXISTS edges_type ON edges(type);
CREATE TABLE IF NOT EXISTS edge_io (edge TEXT, node TEXT, dir TEXT, role TEXT);
CREATE INDEX IF NOT EXISTS eio_node ON edge_io(node);
CREATE INDEX IF NOT EXISTS eio_edge ON edge_io(edge);
CREATE TABLE IF NOT EXISTS edge_tools (edge TEXT, name TEXT, path TEXT, sha256 TEXT);
CREATE TABLE IF NOT EXISTS notes (
  id TEXT PRIMARY KEY, target TEXT, event TEXT, created TEXT, by TEXT,
  text TEXT, setv TEXT);
CREATE INDEX IF NOT EXISTS notes_target ON notes(target);
CREATE TABLE IF NOT EXISTS types (
  id TEXT PRIMARY KEY, name TEXT, applies TEXT, created TEXT, description TEXT,
  patterns TEXT, require TEXT);
CREATE TABLE IF NOT EXISTS hashcache (
  path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, ino INTEGER, sha256 TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(id UNINDEXED, kind UNINDEXED, title, body);
"""


class ProvError(Exception):
    """!
    @brief User-facing error from the store.
    """


def now(precise=False):
    """!
    @brief Current UTC time as ISO 8601 (microseconds if precise).
    """
    t = datetime.datetime.now(datetime.timezone.utc)
    if precise:
        return t.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


def whoami():
    """!
    @brief Default agent name: PROVG_BY, else the login name.
    """
    return os.environ.get("PROVG_BY") or getpass.getuser()


def find_root(start=None):
    """!
    @brief Find the store root: PROVG_ROOT, else the nearest ancestor of
    start (default cwd) holding .provg/.
    @return absolute real path or None
    """
    env = os.environ.get("PROVG_ROOT")
    if env:
        return os.path.realpath(env)
    d = os.path.realpath(start or os.getcwd())
    while True:
        if os.path.isdir(os.path.join(d, ".provg")):
            return d
        up = os.path.dirname(d)
        if up == d:
            return None
        d = up


def init_store(root):
    """!
    @brief Create .provg/ in root (idempotent).
    @return Store
    """
    root = os.path.realpath(root)
    pdir = os.path.join(root, ".provg")
    for k in KINDS:
        os.makedirs(os.path.join(pdir, "records", k), exist_ok=True)
    gi = os.path.join(pdir, ".gitignore")
    if not os.path.exists(gi):
        with open(gi, "w") as fp:
            fp.write("index.sqlite*\ntmp/\n")
    cfg = os.path.join(pdir, "config.json")
    if not os.path.exists(cfg):
        with open(cfg, "w") as fp:
            json.dump({"schema": SCHEMA, "created": now(), "strict_types": False}, fp, indent=1)
            fp.write("\n")
    return Store(root)


class _Cache:
    """!
    @brief Adapter giving Hasher a get/put view of the hashcache table.
    """

    def __init__(self, db):
        self.db = db

    def get(self, key):
        row = self.db.execute(
            "SELECT sha256 FROM hashcache WHERE path=? AND size=? AND mtime_ns=? AND ino=?",
            key).fetchone()
        return row[0] if row else None

    def put(self, key, digest):
        self.db.execute("INSERT OR REPLACE INTO hashcache VALUES (?,?,?,?,?)", (*key, digest))
        self.db.commit()


class Store:
    """!
    @brief A provenance graph rooted at a directory.
    """

    def __init__(self, root=None):
        """!
        @param root Store root; found from cwd if None.
        """
        root = root or find_root()
        if not root or not os.path.isdir(os.path.join(root, ".provg")):
            raise ProvError("no provenance store found (run 'provg init' or set PROVG_ROOT)")
        self.root = os.path.realpath(root)
        self.pdir = os.path.join(self.root, ".provg")
        with open(os.path.join(self.pdir, "config.json")) as fp:
            self.config = json.load(fp)
        self.db = sqlite3.connect(os.path.join(self.pdir, "index.sqlite"), timeout=120)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(DDL)
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(node_files)")]
        if "cdigest" not in cols:   # index from an older provgraph: rebuild
            self._migrate()
        self.hasher = Hasher(_Cache(self.db))
        self._synced = False

    def _migrate(self):
        """!
        @brief Rebuild an index made by an older provgraph, under an
        exclusive lock so that concurrent processes do it once.
        """
        self.db.isolation_level = None
        self.db.execute("BEGIN EXCLUSIVE")
        cols = [r[1] for r in self.db.execute("PRAGMA table_info(node_files)")]
        if "cdigest" not in cols:
            for t in ("seen", "nodes", "node_files", "edges", "edge_io", "edge_tools",
                      "notes", "types", "fts"):
                self.db.execute(f"DROP TABLE IF EXISTS {t}")
            for stmt in DDL.split(";"):
                if stmt.strip():
                    self.db.execute(stmt)
        self.db.execute("COMMIT")
        self.db.isolation_level = ""
        self.sync()

    # ---------------------------------------------------------------- paths

    def relpath(self, path):
        """!
        @brief Store path for a file: relative to root if inside it, else
        absolute.  The final component is not resolved (annex symlinks).
        @return (path, external)
        """
        ap = os.path.abspath(path)
        ap = os.path.join(os.path.realpath(os.path.dirname(ap)), os.path.basename(ap))
        if ap == self.root or ap.startswith(self.root + os.sep):
            return os.path.relpath(ap, self.root), False
        return ap, True

    def abspath(self, spath):
        """!
        @brief Absolute path for a store path.
        """
        return spath if os.path.isabs(spath) else os.path.join(self.root, spath)

    # -------------------------------------------------------------- records

    def _record_path(self, kind, rid):
        return os.path.join(self.pdir, "records", kind, rid[2:4], rid + ".json")

    def _write(self, rec):
        path = self._record_path(rec["kind"], rec["id"])
        if os.path.exists(path):
            return False
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp-%d" % os.getpid()
        with open(tmp, "w") as fp:
            json.dump(rec, fp, indent=1, sort_keys=True, ensure_ascii=False)
            fp.write("\n")
        os.replace(tmp, path)
        return True

    def _read(self, path):
        with open(path) as fp:
            return json.load(fp)

    def record(self, rid):
        """!
        @brief Load the raw JSON record with this full ID.
        """
        kind = {v: k for k, v in KINDS.items()}.get(rid[:2])
        if not kind:
            raise ProvError(f"not an ID: {rid}")
        path = self._record_path(kind, rid)
        if not os.path.exists(path):
            raise ProvError(f"no record {rid}")
        return self._read(path)

    # ---------------------------------------------------------------- index

    def sync(self, full=False):
        """!
        @brief Index records not yet in the index (all if full).
        @return number of records indexed
        """
        if full:
            for t in ("seen", "nodes", "node_files", "edges", "edge_io", "edge_tools",
                      "notes", "types", "fts"):
                self.db.execute(f"DELETE FROM {t}")
            self.db.commit()
        seen = {r[0] for r in self.db.execute("SELECT id FROM seen")}
        todo = {k: [] for k in KINDS}
        rdir = os.path.join(self.pdir, "records")
        for kind in KINDS:
            kdir = os.path.join(rdir, kind)
            if not os.path.isdir(kdir):
                continue
            for sub in os.scandir(kdir):
                if not sub.is_dir():
                    continue
                for ent in os.scandir(sub.path):
                    if ent.name.endswith(".json") and ent.name[:-5] not in seen:
                        todo[kind].append(ent.path)
        n = 0
        for kind in ("type", "node", "edge"):
            for path in sorted(todo[kind]):
                self._index(self._read(path), path)
                n += 1
        notes = [self._read(p) for p in todo["note"]]
        for rec in sorted(notes, key=lambda r: r["created"]):
            self._index(rec, self._record_path("note", rec["id"]))
            n += 1
        self.db.commit()
        self._synced = True
        return n

    def ensure_synced(self):
        """!
        @brief Sync once per Store instance (picks up records from git pulls
        or other processes).
        """
        if not self._synced:
            self.sync()

    def _fts(self, rid, kind, title, body):
        self.db.execute("DELETE FROM fts WHERE id=?", (rid,))
        self.db.execute("INSERT INTO fts VALUES (?,?,?,?)", (rid, kind, title or "", body or ""))

    def _node_text(self, rec, title, summary, attrs):
        parts = [rec["type"], summary or "", canonical(attrs) if attrs else ""]
        if rec.get("value") is not None:
            parts.append(canonical(rec["value"]))
        for f in rec["files"]:
            parts.append(f["path"])
            ext = os.path.splitext(f["path"])[1].lower()
            ap = self.abspath(f["path"])
            if ext in TEXT_EXT and f["size"] <= TEXT_MAX and os.path.exists(ap):
                try:
                    with open(ap, errors="replace") as fp:
                        parts.append(fp.read())
                except OSError:
                    pass
        return "\n".join(parts)

    def _index(self, rec, path):
        kind = rec["kind"]
        rid = rec["id"]
        # Claiming the ID in `seen` is the first write of the transaction, so
        # concurrent processes indexing the same record cannot both proceed.
        cur = self.db.execute("INSERT OR IGNORE INTO seen VALUES (?,?,?)", (rid, kind, path))
        if cur.rowcount == 0:
            return
        if kind == "node":
            attrs = rec.get("attrs") or {}
            self.db.execute(
                "INSERT OR REPLACE INTO nodes VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (rid, rec["type"], rec["fileset"], rec["created"], rec.get("by"),
                 rec.get("title"), rec.get("summary"), canonical(attrs),
                 canonical(rec.get("value")) if rec.get("value") is not None else None,
                 len(rec["files"]), sum(f["size"] for f in rec["files"])))
            for f in rec["files"]:
                self.db.execute("INSERT INTO node_files VALUES (?,?,?,?,?,?)",
                                (rid, f["path"], f["sha256"], f["size"],
                                 int(f.get("external", False)), f.get("cdigest")))
            self._fts(rid, "node", rec.get("title"), self._node_text(rec, rec.get("title"),
                                                                     rec.get("summary"), attrs))
        elif kind == "edge":
            cmd = rec.get("command") or {}
            ctext = cmd.get("shell") or " ".join(cmd.get("argv") or [])
            self.db.execute(
                "INSERT OR REPLACE INTO edges VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (rid, rec["type"], rec["ekind"], rec["recipe"], rec["created"],
                 rec.get("started"), rec.get("ended"), rec.get("by"), rec.get("agent"),
                 ctext, rec.get("note"), canonical(rec.get("params") or {}), rec.get("exit")))
            for d in ("inputs", "outputs"):
                for io in rec[d]:
                    self.db.execute("INSERT INTO edge_io VALUES (?,?,?,?)",
                                    (rid, io["node"], d[:-4] if d == "inputs" else "out", io.get("role")))
            for t in rec.get("tools") or []:
                self.db.execute("INSERT INTO edge_tools VALUES (?,?,?,?)",
                                (rid, t["name"], t["path"], t["sha256"]))
            body = "\n".join([rec["type"], rec["ekind"], ctext, rec.get("note") or "",
                              canonical(rec.get("params") or {}), rec.get("agent") or ""])
            self._fts(rid, "edge", rec["type"], body)
        elif kind == "note":
            self.db.execute("INSERT OR REPLACE INTO notes VALUES (?,?,?,?,?,?,?)",
                            (rid, rec["target"], rec["event"], rec["created"], rec.get("by"),
                             rec.get("text"), canonical(rec.get("set") or {})))
            self._apply_note(rec)
        elif kind == "type":
            self.db.execute("INSERT OR REPLACE INTO types VALUES (?,?,?,?,?,?,?)",
                            (rid, rec["name"], rec["applies"], rec["created"],
                             rec.get("description"), canonical(rec.get("patterns") or []),
                             canonical(rec.get("require") or [])))

    def _apply_note(self, rec):
        sv = rec.get("set") or {}
        tgt = rec["target"]
        if tgt.startswith("n-"):
            row = self.db.execute("SELECT * FROM nodes WHERE id=?", (tgt,)).fetchone()
            if not row:
                return
            title = sv.get("title", row["title"])
            summary = sv.get("summary", row["summary"])
            attrs = json.loads(row["attrs"] or "{}")
            for k, v in (sv.get("attrs") or {}).items():
                if v is None:
                    attrs.pop(k, None)
                else:
                    attrs[k] = v
            self.db.execute("UPDATE nodes SET title=?, summary=?, attrs=? WHERE id=?",
                            (title, summary, canonical(attrs), tgt))
            try:
                nrec = self.record(tgt)
            except ProvError:
                return
            body = self._node_text(nrec, title, summary, attrs)
            notes = [r[0] for r in self.db.execute(
                "SELECT text FROM notes WHERE target=? AND text IS NOT NULL", (tgt,))]
            self._fts(tgt, "node", title, body + "\n" + "\n".join(notes))
        elif tgt.startswith("e-") and rec.get("text"):
            row = self.db.execute("SELECT note FROM edges WHERE id=?", (tgt,)).fetchone()
            if row:
                note = ((row["note"] or "") + "\n" + rec["text"]).strip()
                self.db.execute("UPDATE edges SET note=? WHERE id=?", (note, tgt))

    # ---------------------------------------------------------------- types

    def types(self, applies=None):
        """!
        @brief Current type definitions (latest record per name).
        @return dict name -> row dict
        """
        self.ensure_synced()
        out = {}
        q = "SELECT * FROM types ORDER BY created"
        for r in self.db.execute(q):
            if applies and r["applies"] != applies:
                continue
            out[r["name"]] = dict(r)
        return out

    def define_type(self, name, applies="node", description="", patterns=(), require=(), by=None):
        """!
        @brief Define or redefine a named type.
        @param patterns fnmatch globs on store paths that recognize the type
        @param require attr names nodes of this type should carry
        """
        if applies not in ("node", "edge"):
            raise ProvError("applies must be node or edge")
        rec = {"schema": SCHEMA, "kind": "type", "name": name, "applies": applies,
               "description": description, "patterns": list(patterns),
               "require": list(require), "created": now(True), "by": by or whoami()}
        rec["id"] = "t-" + sha256_json(rec)[:16]
        self._write(rec)
        self._index(rec, self._record_path("type", rec["id"]))
        self.db.commit()
        return rec

    def guess_type(self, spaths):
        """!
        @brief Recognize a node type from its file paths.

        A type matches when every path matches one of its patterns; among
        matches the one with the most specific (longest) pattern wins.
        """
        best = None
        for name, t in self.types("node").items():
            pats = json.loads(t["patterns"] or "[]")
            if not pats or not spaths:
                continue
            score = 0
            ok = True
            for p in spaths:
                hit = [len(pat) for pat in pats if fnmatch.fnmatch(p, pat)]
                if not hit:
                    ok = False
                    break
                score = max(score, max(hit))
            if ok and (best is None or score > best[0]):
                best = (score, name)
        return best[1] if best else None

    def check_type(self, name, applies):
        """!
        @brief Warn (or raise if strict_types) about an undefined type.
        @return warning string or None
        """
        if name in ("adhoc", "select", "alias", "collect"):
            return None
        if name in self.types(applies):
            return None
        msg = f"{applies} type '{name}' is not defined (provg type add)"
        if self.config.get("strict_types"):
            raise ProvError(msg)
        return msg

    # ---------------------------------------------------------------- nodes

    def file_entries(self, paths):
        """!
        @brief Hash paths (files or directories) into sorted file entries.
        """
        files = {}
        for p in paths:
            if not os.path.lexists(p):
                raise ProvError(f"no such file: {p}")
            for fn in expand(p):
                sp, ext = self.relpath(fn)
                try:
                    digest, size = self.hasher.file(fn)
                except FileNotFoundError:
                    raise ProvError(f"cannot read {fn} (dropped annex content?)")
                files[sp] = {"path": sp, "sha256": digest, "size": size, "external": ext}
                cd = content_digest(fn)
                if cd:
                    files[sp]["cdigest"] = cd
        return [files[k] for k in sorted(files)]

    @staticmethod
    def fileset_hash(files):
        """!
        @brief Hash identifying a set of (path, content).
        """
        return sha256_json([[f["path"], f["sha256"]] for f in files])

    @staticmethod
    def node_id(ntype, files, value=None):
        """!
        @brief Content-derived node ID.
        """
        return "n-" + sha256_json({"type": ntype, "value": value,
                                   "files": [[f["path"], f["sha256"]] for f in files]})[:16]

    def add_node(self, paths=(), ntype=None, value=None, title=None, summary=None,
                 attrs=None, by=None, link=True):
        """!
        @brief Add (or find) the node for these files/value.

        If the node already exists, new title/summary/attrs become a note.
        @return (node record, created: bool, warnings list)
        """
        files = self.file_entries(paths)
        if not files and value is None:
            raise ProvError("a node needs files or a value")
        warn = []
        if not ntype:
            ntype = self.guess_type([f["path"] for f in files]) or "adhoc"
        w = self.check_type(ntype, "node")
        if w:
            warn.append(w)
        nid = self.node_id(ntype, files, value)
        path = self._record_path("node", nid)
        if os.path.exists(path):
            rec = self._read(path)
            self._index(rec, path)
            sv = {}
            if title:
                sv["title"] = title
            if summary:
                sv["summary"] = summary
            if attrs:
                sv["attrs"] = attrs
            if sv:
                cur = self.node(nid)
                if any(cur.get(k) != v for k, v in sv.items() if k != "attrs") or \
                   any(cur["attrs"].get(k) != v for k, v in (attrs or {}).items()):
                    self.annotate(nid, sv, by=by)
            self.db.commit()
            return rec, False, warn
        rec = {"schema": SCHEMA, "kind": "node", "id": nid, "type": ntype,
               "files": files, "fileset": self.fileset_hash(files), "value": value,
               "title": title, "summary": summary, "attrs": attrs or {},
               "created": now(), "by": by or whoami()}
        t = self.types("node").get(ntype)
        if t:
            missing = [a for a in json.loads(t["require"] or "[]") if a not in (attrs or {})]
            if missing:
                warn.append(f"node type '{ntype}' expects attrs {missing}")
        self._write(rec)
        self._index(rec, path)
        self.db.commit()
        if link and files:
            self._link_containers(rec)
            self._link_parts(rec)
        return rec, True, warn

    def _link_containers(self, rec):
        """!
        @brief Add structural edges from existing nodes whose files include
        all of this node's files (same path and content).
        """
        cands = None
        for f in rec["files"]:
            ids = {r[0] for r in self.db.execute(
                "SELECT node FROM node_files WHERE path=? AND sha256=?", (f["path"], f["sha256"]))}
            cands = ids if cands is None else cands & ids
            if not cands:
                return
        cands.discard(rec["id"])
        for m in sorted(cands)[:10]:
            row = self.db.execute("SELECT fileset, nfiles FROM nodes WHERE id=?", (m,)).fetchone()
            etype = "alias" if row["fileset"] == rec["fileset"] else "select"
            self.add_edge(etype, "structural", inputs=[(None, m)], outputs=[(None, rec["id"])],
                          deterministic=True, by="provg")

    def _link_parts(self, rec):
        """!
        @brief Add one structural "collect" edge from the existing nodes whose
        files are all among this node's files (eg per-file outputs gathered
        as one input of a later step).
        """
        mine = {(f["path"], f["sha256"]) for f in rec["files"]}
        if len(mine) < 2:
            return
        parts = set()
        for path, sha in mine:
            for (nid,) in self.db.execute(
                    "SELECT node FROM node_files WHERE path=? AND sha256=?", (path, sha)):
                if nid == rec["id"] or nid in parts:
                    continue
                theirs = {(r[0], r[1]) for r in self.db.execute(
                    "SELECT path, sha256 FROM node_files WHERE node=?", (nid,))}
                if theirs < mine:
                    parts.add(nid)
        if parts:
            self.add_edge("collect", "structural", inputs=[(None, n) for n in sorted(parts)],
                          outputs=[(None, rec["id"])], deterministic=True, by="provg")

    def relink(self):
        """!
        @brief Add missing structural edges for all nodes (after upgrades).
        @return number of nodes examined
        """
        self.ensure_synced()
        ids = [r[0] for r in self.db.execute("SELECT id FROM nodes")]
        for nid in ids:
            rec = self.record(nid)
            if rec["files"]:
                self._link_containers(rec)
                self._link_parts(rec)
        return len(ids)

    def find_node(self, paths, ntype=None):
        """!
        @brief Find an existing node with exactly this file content.
        @return node id or None (prefers matching type, then newest)
        """
        files = self.file_entries(paths)
        fs = self.fileset_hash(files)
        rows = self.db.execute(
            "SELECT id, type FROM nodes WHERE fileset=? AND value IS NULL ORDER BY created DESC",
            (fs,)).fetchall()
        for r in rows:
            if ntype is None or r["type"] == ntype:
                return r["id"]
        return None

    def node_for(self, paths, ntype=None, **kw):
        """!
        @brief Existing node with this content (any type if ntype None),
        else a new one.
        @return (node id, warnings)
        """
        nid = self.find_node(paths, ntype)
        if nid:
            if kw.get("attrs") or kw.get("title"):
                self.add_node(paths, self.node(nid)["type"], **kw)
            return nid, []
        rec, _, warn = self.add_node(paths, ntype, **kw)
        return rec["id"], warn

    def resolve(self, ref):
        """!
        @brief Resolve a full ID or a unique ID prefix to a full ID.
        """
        self.ensure_synced()
        if ref[:2] not in ("n-", "e-", "a-", "t-"):
            raise ProvError(f"not an ID: {ref}")
        rows = self.db.execute("SELECT id FROM seen WHERE id LIKE ?", (ref + "%",)).fetchall()
        if not rows:
            raise ProvError(f"no item matches {ref}")
        if len(rows) > 1:
            raise ProvError(f"ambiguous ID prefix {ref}: " + ", ".join(r[0] for r in rows[:5]))
        return rows[0][0]

    def node(self, nid):
        """!
        @brief Node as a dict: index row (current annotations) plus files.
        """
        row = self.db.execute("SELECT * FROM nodes WHERE id=?", (nid,)).fetchone()
        if not row:
            raise ProvError(f"no node {nid}")
        d = dict(row)
        d["attrs"] = json.loads(d["attrs"] or "{}")
        d["value"] = json.loads(d["value"]) if d["value"] else None
        d["files"] = [dict(r) for r in self.db.execute(
            "SELECT path, sha256, size, external, cdigest FROM node_files WHERE node=? ORDER BY path",
            (nid,))]
        return d

    def edge(self, eid):
        """!
        @brief Edge as a dict (full record plus any notes text).
        """
        rec = self.record(eid)
        row = self.db.execute("SELECT note FROM edges WHERE id=?", (eid,)).fetchone()
        if row:
            rec["note"] = row["note"]
        return rec

    # ---------------------------------------------------------------- edges

    def add_edge(self, etype, ekind="command", inputs=(), outputs=(), command=None,
                 cwd=None, tools=(), versions=None, env=None, params=None, note=None,
                 by=None, agent=None, started=None, ended=None, exit=None,
                 deterministic=False):
        """!
        @brief Record a transformation.

        @param inputs, outputs sequences of (role, node id)
        @param command {"argv": [...]} or {"shell": "..."} or None
        @param tools sequence of {"name", "path", "sha256"}
        @param deterministic if True the edge ID is the recipe (no time), so
               re-adding is a no-op (used for structural edges)
        @return edge record
        """
        if ekind not in EDGE_KINDS:
            raise ProvError(f"edge kind must be one of {EDGE_KINDS}")
        inputs = [{"role": r, "node": n} for r, n in inputs]
        outputs = [{"role": r, "node": n} for r, n in outputs]
        tools = sorted(tools, key=lambda t: (t["name"], t["path"]))
        recipe = sha256_json({
            "type": etype, "ekind": ekind, "command": command,
            "inputs": sorted([[i["role"] or "", i["node"]] for i in inputs]),
            "tools": [[t["name"], t["sha256"]] for t in tools],
            "versions": versions or {}, "env": env or {}, "params": params or {}})
        started = started or now(True)
        host = socket.gethostname()
        by = by or whoami()
        if deterministic:
            eid = "e-" + sha256_json({"recipe": recipe,
                                      "outputs": sorted(o["node"] for o in outputs)})[:16]
        else:
            eid = "e-" + sha256_json({"recipe": recipe, "started": started, "host": host,
                                      "by": by, "nonce": uuid.uuid4().hex,
                                      "outputs": sorted(o["node"] for o in outputs)})[:16]
        rec = {"schema": SCHEMA, "kind": "edge", "id": eid, "type": etype, "ekind": ekind,
               "inputs": inputs, "outputs": outputs, "command": command, "cwd": cwd,
               "tools": tools, "versions": versions or {}, "env": env or {},
               "params": params or {}, "note": note, "recipe": recipe,
               "by": by, "agent": agent, "host": host, "started": started,
               "ended": ended or now(True), "exit": exit, "created": now()}
        if self._write(rec):
            self._index(rec, self._record_path("edge", eid))
            self.db.commit()
        return rec

    # ---------------------------------------------------------------- notes

    def annotate(self, target, setv=None, text=None, event="annotate", by=None):
        """!
        @brief Attach a note to a node or edge (changes annotations or logs
        an event such as purge).
        """
        rec = {"schema": SCHEMA, "kind": "note", "id": "a-" + uuid.uuid4().hex[:16],
               "target": target, "event": event, "set": setv or {}, "text": text,
               "created": now(True), "by": by or whoami()}
        self._write(rec)
        self._index(rec, self._record_path("note", rec["id"]))
        self.db.commit()
        return rec

    def notes(self, target):
        """!
        @brief Notes on an item, oldest first.
        """
        return [dict(r) for r in self.db.execute(
            "SELECT * FROM notes WHERE target=? ORDER BY created", (target,))]

    # -------------------------------------------------------------- queries

    def producers(self, nid):
        """!
        @brief IDs of edges that output this node (newest first).
        """
        return [r[0] for r in self.db.execute(
            "SELECT e.id FROM edge_io io JOIN edges e ON e.id=io.edge "
            "WHERE io.node=? AND io.dir='out' ORDER BY e.started DESC", (nid,))]

    def consumers(self, nid):
        """!
        @brief IDs of edges that take this node as input.
        """
        return [r[0] for r in self.db.execute(
            "SELECT e.id FROM edge_io io JOIN edges e ON e.id=io.edge "
            "WHERE io.node=? AND io.dir='in' ORDER BY e.started", (nid,))]

    def edge_io(self, eid, direction):
        """!
        @brief [(role, node id)] of an edge's inputs ('in') or outputs ('out').
        """
        return [(r["role"], r["node"]) for r in self.db.execute(
            "SELECT role, node FROM edge_io WHERE edge=? AND dir=?", (eid, direction))]

    def list_nodes(self, ntype=None, attrs=None, by=None, path=None, limit=None):
        """!
        @brief Nodes filtered by type (glob), attrs (k=v exact), creator and
        file path glob.  Newest first.
        """
        self.ensure_synced()
        q = "SELECT id FROM nodes WHERE 1=1"
        a = []
        if ntype:
            q += " AND type GLOB ?"
            a.append(ntype)
        if by:
            q += " AND by=?"
            a.append(by)
        if path:
            q += " AND id IN (SELECT node FROM node_files WHERE path GLOB ?)"
            a.append(path)
        q += " ORDER BY created DESC"
        out = []
        for r in self.db.execute(q, a):
            n = self.node(r[0])
            if attrs and any(str(n["attrs"].get(k)) != v for k, v in attrs.items()):
                continue
            out.append(n)
            if limit and len(out) >= limit:
                break
        return out

    def list_edges(self, etype=None, ekind=None, by=None, limit=None):
        """!
        @brief Edges filtered by type (glob), kind and creator; newest first.
        """
        self.ensure_synced()
        q = "SELECT * FROM edges WHERE 1=1"
        a = []
        if etype:
            q += " AND type GLOB ?"
            a.append(etype)
        if ekind:
            q += " AND ekind=?"
            a.append(ekind)
        if by:
            q += " AND by=?"
            a.append(by)
        q += " ORDER BY started DESC"
        if limit:
            q += f" LIMIT {int(limit)}"
        return [dict(r) for r in self.db.execute(q, a)]

    def search(self, text, kind=None, limit=50):
        """!
        @brief Full-text search (sqlite FTS5 syntax) over nodes and edges.
        @return list of (id, kind, title, snippet)
        """
        self.ensure_synced()
        q = ("SELECT id, kind, title, snippet(fts, 3, '[', ']', '...', 12) FROM fts "
             "WHERE fts MATCH ?")
        a = [text]
        if kind:
            q += " AND kind=?"
            a.append(kind)
        q += f" ORDER BY rank LIMIT {int(limit)}"
        try:
            return [tuple(r) for r in self.db.execute(q, a)]
        except sqlite3.OperationalError as err:
            raise ProvError(f"bad search expression: {err}")

    # ---------------------------------------------------------------- files

    def file_status(self, f):
        """!
        @brief State of one node file: ok, modified, absent (annex content
        dropped), missing, or changed-key (annex points at other content).
        """
        ap = self.abspath(f["path"])
        ak = annex_key(ap)
        if ak:
            if ak[0] != f["sha256"]:
                return "modified"
            return "ok" if os.path.exists(ap) else "absent"
        if not os.path.exists(ap):
            return "missing"
        try:
            digest, _ = self.hasher.file(ap)
        except OSError:
            return "missing"
        return "ok" if digest == f["sha256"] else "modified"

    def _git(self, args, cwd):
        return subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True)

    def purge(self, nid, reason=None, dry_run=False, by=None):
        """!
        @brief Remove a node's file content while keeping its records.

        Annexed files are dropped (git annex drop --force); untracked plain
        files are deleted; files committed to git are left alone (purging
        them frees nothing).  External files are never touched.
        @return list of (path, action)
        """
        n = self.node(nid)
        acts = []
        for f in n["files"]:
            ap = self.abspath(f["path"])
            st = self.file_status(f)
            if f["external"]:
                acts.append((f["path"], "skip external"))
            elif st in ("absent", "missing"):
                acts.append((f["path"], "already " + st))
            elif st == "modified":
                acts.append((f["path"], "skip modified (content is not this node's)"))
            elif annex_key(ap):
                acts.append((f["path"], "annex drop"))
                if not dry_run:
                    r = self._git(["annex", "drop", "--force", os.path.basename(ap)],
                                  os.path.dirname(ap))
                    if r.returncode != 0:
                        acts[-1] = (f["path"], "drop failed: " + r.stderr.strip())
            else:
                r = self._git(["ls-files", "--error-unmatch", os.path.basename(ap)],
                              os.path.dirname(ap))
                if r.returncode == 0:
                    acts.append((f["path"], "skip (tracked in git)"))
                else:
                    acts.append((f["path"], "delete"))
                    if not dry_run:
                        os.remove(ap)
        done = [p for p, a in acts if a in ("annex drop", "delete")]
        if done and not dry_run:
            self.annotate(nid, text=f"purged {len(done)} file(s)" + (f": {reason}" if reason else ""),
                          event="purge", by=by)
        return acts

    def fetch(self, nid):
        """!
        @brief Get dropped annex content back (git annex get).
        @return list of (path, result)
        """
        out = []
        for f in self.node(nid)["files"]:
            ap = self.abspath(f["path"])
            if annex_key(ap) and not os.path.exists(ap):
                r = self._git(["annex", "get", os.path.basename(ap)], os.path.dirname(ap))
                out.append((f["path"], "got" if r.returncode == 0 else r.stderr.strip()))
            else:
                out.append((f["path"], self.file_status(f)))
        return out

    # ---------------------------------------------------------------- repro

    def repro(self, etype=None):
        """!
        @brief Compare executions.

        - same recipe, different outputs :: nondeterministic (or inputs
          not fully captured)
        - same type/command/inputs but different tool hashes, same outputs
          :: tool change without effect on results ("cosmetic")
        - ... different outputs :: tool change that changed results
        @return list of dicts
        """
        self.ensure_synced()
        q = "SELECT id, recipe, type, command FROM edges WHERE ekind='command'"
        a = []
        if etype:
            q += " AND type GLOB ?"
            a.append(etype)
        rows = [dict(r) for r in self.db.execute(q, a)]

        def outs(eid):
            return tuple(sorted(n for _, n in self.edge_io(eid, "out")))

        def content(nodes):
            out = set()
            for nid in nodes:
                for f in self.node(nid)["files"]:
                    out.add((f["path"], f.get("cdigest") or f["sha256"]))
            return frozenset(out)

        def verdict(eids, same, differ):
            vs = {outs(e) for e in eids}
            if len(vs) == 1:
                return same
            if len({content(v) for v in vs}) == 1:
                return same + " (by content; containers differ)"
            return differ

        def ins(eid):
            return tuple(sorted(n for _, n in self.edge_io(eid, "in")))

        out = []
        by_recipe = {}
        for r in rows:
            by_recipe.setdefault(r["recipe"], []).append(r["id"])
        for rcp, ids in by_recipe.items():
            if len(ids) > 1:
                out.append({"what": "rerun", "recipe": rcp, "edges": ids,
                            "verdict": verdict(ids, "identical outputs",
                                               "nondeterministic outputs")})
        by_call = {}
        for r in rows:
            by_call.setdefault((r["type"], r["command"], ins(r["id"])), {}).setdefault(
                r["recipe"], []).append(r["id"])
        for key, recipes in by_call.items():
            if len(recipes) < 2:
                continue
            reps = [ids[0] for ids in recipes.values()]
            out.append({"what": "tool change", "type": key[0], "command": key[1],
                        "edges": reps,
                        "verdict": verdict(reps, "same outputs (cosmetic)", "outputs changed")})
        return out
