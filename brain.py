#!/usr/bin/env python3
"""Living Brain: a local, model-independent memory layer.

Markdown files are the source of truth. This script turns them into small
"atoms" in a SQLite full-text index and serves them over MCP (stdio) so any
MCP client (Claude Code, Claude Desktop, Cursor) can recall them.

Standard library only. Python 3.9+. SQLite must have FTS5 (macOS python3 does).

Commands:
  reindex        rebuild the index from the Markdown notes
  recall "text"  search from the command line
  stats          what is in the index
  sync-inbox     copy notes saved with `remember` into your notes folder
  serve          run the MCP server (this is what clients launch)
  dashboard      open a read-only local web page to look inside the index

Settings (environment variables, all optional):
  BRAIN_ROOT      folder that holds your Markdown notes (default: examples/notes next to this file)
  BRAIN_SOURCES   rules file that says which notes to index (default: sources.txt next to this file)
  BRAIN_DB        the search index, rebuilt any time (default: ~/.living-brain/brain.db)
  BRAIN_INBOX     where `remember` writes new notes (default: ~/.living-brain/inbox)
  BRAIN_SYNC_DIR  where `sync-inbox` copies them (default: BRAIN_ROOT/inbox)
  BRAIN_AUDIENCE  cloud (default) hides local-only notes; local includes them
  BRAIN_LOCAL_WORDS  extra comma-separated words that mark a note local-only
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
from pathlib import Path

VERSION = "0.1.0"
HERE = Path(__file__).resolve().parent
ROOT = Path(os.environ.get("BRAIN_ROOT", str(HERE / "examples" / "notes"))).expanduser()
DB_PATH = Path(os.environ.get("BRAIN_DB", "~/.living-brain/brain.db")).expanduser()
INBOX = Path(os.environ.get("BRAIN_INBOX", "~/.living-brain/inbox")).expanduser()
SYNC_DIR = Path(os.environ.get("BRAIN_SYNC_DIR", str(ROOT / "inbox"))).expanduser()
SOURCES_FILE = Path(os.environ.get("BRAIN_SOURCES", str(HERE / "sources.txt"))).expanduser()
DEFAULT_AUDIENCE = os.environ.get("BRAIN_AUDIENCE", "cloud")  # cloud | local
MAX_CHARS = 1800
MIN_BODY = 80
RESULT_CHARS = 1800

SCHEMA = """
CREATE TABLE IF NOT EXISTS atoms(
  id TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  title TEXT NOT NULL,
  heading TEXT,
  body TEXT NOT NULL,
  status TEXT NOT NULL,
  local_only INTEGER NOT NULL DEFAULT 0,
  as_of TEXT,
  versions TEXT,
  indexed_at TEXT
);
CREATE VIRTUAL TABLE IF NOT EXISTS atoms_fts USING fts5(
  title, body, tags, aliases, tokenize='porter unicode61'
);
CREATE TABLE IF NOT EXISTS retired(id TEXT PRIMARY KEY, reason TEXT, at TEXT);
CREATE TABLE IF NOT EXISTS access_log(ts TEXT, tool TEXT, audience TEXT, query TEXT, result_ids TEXT);
CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT);
"""

# ---------------------------------------------------------------- parsing

FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^(#{1,3})\s+(.*\S)\s*$")
DATE_RE = re.compile(r"\b(20\d\d-\d\d-\d\d)\b")
CAMEL = re.compile(r"\b[a-z]+(?:[A-Z][a-z0-9]*)+\b")

# Tool versions found in the text of a note. Each key is a tool name; each pattern
# captures a version. If a pattern has two groups, the first is an operator such as ">=".
# These are examples. Edit them to match the tools you write notes about.
# You can also list versions in a note's front matter:  versions: python 3.12, node 22.4.0
VER_PATTERNS = {
    "python": [r"\bpython\s*([>=<]*)\s*v?(3\.\d+(?:\.\d+)?)"],
    "node": [r"\bnode(?:\.js)?\s*([>=<]*)\s*v?(\d+\.\d+(?:\.\d+)?)"],
    "widgetc": [r"\bwidgetc\s*([>=<]*)\s*v?(\d+\.\d+(?:\.\d+)?)"],  # fictional tool used by the examples
}

# Atoms matching these are marked local-only: they are kept out of answers to cloud
# models (BRAIN_AUDIENCE=cloud, the default). This is a generic example list. Add the
# words that mark private material in your own notes, here or in BRAIN_LOCAL_WORDS.
# It is broad on purpose: a false positive only hides a note from cloud models.
LOCAL_PATTERNS = [
    re.compile(r"\bNDA\b"),
    re.compile(r"\b(confidential|embargo(?:ed)?|internal only|do not share|private)\b", re.I),
]
_extra = [w.strip() for w in os.environ.get("BRAIN_LOCAL_WORDS", "").split(",") if w.strip()]
if _extra:
    LOCAL_PATTERNS.append(re.compile(r"\b(%s)\b" % "|".join(re.escape(w) for w in _extra), re.I))

# Atoms matching these are never indexed.
SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(mnemonic|seed phrase|seed|secret key|private key)\b\s*[:=]\s*[`\"']?(?:\w+\s+){11,}"),
    re.compile(r"(?i)\b(secret|private|seed)[\w ]{0,20}[:=]\s*[`\"']?(?:0x)?[0-9a-f]{64}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),
]

STOPWORDS = set(
    "a an the of to in on for and or is are was were be been it its this that with as at by from "
    "how what why when which do does did i my me we you your can should would could about into not no".split()
)


def parse_front(text):
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n?", text, re.S)
    meta = {}
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip().strip("\"'")
        text = text[m.end():]
    return meta, text


def sections(text):
    """Split Markdown into (heading_path, body) by H1-H3, ignoring code fences."""
    stack, lines, out = [], [], []
    in_fence = False

    def flush():
        body = "\n".join(lines).strip()
        if body:
            out.append((" > ".join(t for _, t in stack), body))
        lines.clear()

    for line in text.splitlines():
        if FENCE.match(line):
            in_fence = not in_fence
        m = None if in_fence else HEADING.match(line)
        if m:
            flush()
            level = len(m.group(1))
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, m.group(2).strip()))
        else:
            lines.append(line)
    flush()
    return out


def split_long(body):
    if len(body) <= MAX_CHARS:
        return [body]
    paras, buf, in_f = [], [], False
    for line in body.splitlines():
        if FENCE.match(line):
            in_f = not in_f
        if not line.strip() and not in_f:
            if buf:
                paras.append("\n".join(buf))
                buf = []
        else:
            buf.append(line)
    if buf:
        paras.append("\n".join(buf))
    chunks, cur = [], ""
    for p in paras:
        if cur and len(cur) + 2 + len(p) > MAX_CHARS:
            chunks.append(cur)
            cur = p
        else:
            cur = (cur + "\n\n" + p) if cur else p
    if cur:
        chunks.append(cur)
    return chunks


def extract_versions(text):
    """Find tool versions. A '>= 0.22' stays as '>=0.22' (that version or newer)."""
    found = {}
    for key, pats in VER_PATTERNS.items():
        vals = set()
        for p in pats:
            for m in re.finditer(p, text, re.I):
                ver = m.group(m.lastindex)
                op = m.group(1) if m.lastindex > 1 else ""
                vals.add((">=" + ver) if ">=" in op else ver)
        if vals:
            found[key] = sorted(vals)
    return found


def parse_version_list(text):
    """'python 3.12, widgetc >=1.4' -> {'python': ['3.12'], 'widgetc': ['>=1.4']}"""
    out = {}
    for part in (text or "").split(","):
        m = re.match(r"\s*([A-Za-z][\w.+-]*)\s+([>=<]*)\s*v?(\d+(?:\.\d+)*)\s*$", part)
        if m:
            ver = (">=" + m.group(3)) if ">=" in m.group(2) else m.group(3)
            out.setdefault(m.group(1).lower(), []).append(ver)
    return out


def parse_tool_version(text):
    """'python 3.12' -> ('python', '3.12'); anything else -> (None, None)"""
    m = re.match(r"\s*([A-Za-z][\w.+-]*)\s+v?(\d+(?:\.\d+)*)\s*$", text or "")
    return (m.group(1).lower(), m.group(2)) if m else (None, None)


def _nums(v):
    return tuple(int(x) for x in re.findall(r"\d+", v))


def ver_matches(recorded, target):
    """Does a recorded version ('0.23', '0.23.0' or '>=0.22') cover the target version?"""
    if recorded.startswith(">="):
        return _nums(target) >= _nums(recorded)
    return recorded.startswith(target) or target.startswith(recorded)


def alias_words(text):
    out = set()
    for w in CAMEL.findall(text):
        parts = re.findall(r"[A-Z]?[a-z0-9]+", w)
        if len(parts) > 1:
            out.add(" ".join(parts).lower())
    return " ".join(sorted(out))


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:48] or "note"


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- database

def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    if not os.environ.get("BRAIN_NO_WAL"):
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.DatabaseError:
            pass
    conn.executescript(SCHEMA)
    return conn


def load_rules():
    rules = []
    if not SOURCES_FILE.is_file():
        raise RuntimeError("sources file not found: %s" % SOURCES_FILE)
    for raw in SOURCES_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        glob_pat = parts[0]
        status = parts[1] if len(parts) > 1 and parts[1] else "unverified"
        local = len(parts) > 2 and parts[2].lower() == "local"
        rules.append((glob_pat, status, local))
    return rules


def discover(rules):
    seen, files = set(), []
    base = glob.escape(str(ROOT))
    for pat, status, local in rules:
        for p in sorted(glob.glob(os.path.join(base, pat), recursive=True)):
            path = Path(p)
            if path.is_file() and path not in seen:
                seen.add(path)
                files.append((path, status, local))
    return files


def ingest_file(conn, path, rel, rule_status, rule_local, stats):
    text = path.read_text(encoding="utf-8", errors="replace")
    meta, body = parse_front(text)
    status = meta.get("status") or rule_status
    if status == "auto":
        status = "verified" if re.search(r"\bverified\b", meta.get("description", ""), re.I) else "unverified"
    if status not in ("verified", "unverified", "idea"):
        status = "unverified"
    local_meta = meta.get("local_only", "").lower() == "true"
    chunks = []
    for heading, sec in sections(body):
        for piece in split_long(sec):
            chunks.append([heading, piece])
    # merge tiny chunks into the previous one
    merged = []
    for heading, piece in chunks:
        if len(piece) < MIN_BODY and merged:
            tail = heading.split(" > ")[-1] if heading else ""
            merged[-1][1] += "\n\n" + (("**%s** " % tail) if tail else "") + piece
        else:
            merged.append([heading, piece])
    h1 = next((h.split(" > ")[0] for h, _ in merged if h), "")
    doc_title = meta.get("name") or h1 or path.stem
    file_versions = extract_versions(body)
    front_versions = parse_version_list(meta.get("versions", ""))
    for k, v in front_versions.items():
        file_versions.setdefault(k, []).extend(v)
    single = {k: v for k, v in file_versions.items() if len(set(v)) == 1}
    tag_text = " ".join([
        path.stem.replace("-", " ").replace("_", " "),
        meta.get("tags", ""),
        meta.get("description", ""),
    ])
    file_dates = DATE_RE.findall(body)
    file_latest = max(file_dates) if file_dates else None
    added = 0
    for heading, piece in merged:
        if any(p.search(piece) for p in SECRET_PATTERNS):
            stats["skipped_secret"] += 1
            continue
        local = rule_local or local_meta or any(p.search(piece) for p in LOCAL_PATTERNS)
        dates = DATE_RE.findall(piece)
        as_of = max(dates) if dates else (file_latest or meta.get("added") or "undated")
        versions = extract_versions(piece)
        for k, v in single.items():
            versions.setdefault(k, v)
        for k, v in front_versions.items():
            versions[k] = sorted(set(versions.get(k, []) + v))
        parts = heading.split(" > ") if heading else []
        if parts and parts[0] in (doc_title, h1):
            parts = parts[1:]
        heading_short = " > ".join(parts)
        atom_id = hashlib.sha1(("%s|%s|%s" % (doc_title, heading_short, piece)).encode("utf-8")).hexdigest()[:12]
        cur = conn.execute(
            "INSERT OR IGNORE INTO atoms(id,source,title,heading,body,status,local_only,as_of,versions,indexed_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            (atom_id, rel, doc_title, heading_short, piece, status, 1 if local else 0, as_of,
             json.dumps(versions), now()),
        )
        if cur.rowcount == 0:
            stats["duplicates"] += 1
            continue
        conn.execute(
            "INSERT INTO atoms_fts(rowid,title,body,tags,aliases) VALUES(?,?,?,?,?)",
            (cur.lastrowid, ("%s %s" % (doc_title, heading_short)).strip(), piece, tag_text, alias_words(piece)),
        )
        added += 1
        stats["atoms"] += 1
        if local:
            stats["local_only"] += 1
    stats["files"] += 1
    return added


def reindex():
    if not ROOT.is_dir():
        raise RuntimeError(
            "Notes folder not reachable: %s. Is the drive mounted and BRAIN_ROOT right? "
            "The existing index was left untouched." % ROOT
        )
    rules = load_rules()
    files = discover(rules)
    conn = connect()
    stats = {"files": 0, "atoms": 0, "local_only": 0, "duplicates": 0, "skipped_secret": 0}
    with conn:
        conn.execute("DELETE FROM atoms")
        conn.execute("DELETE FROM atoms_fts")
        for path, status, local in files:
            rel = path.relative_to(ROOT).as_posix()
            ingest_file(conn, path, rel, status, local, stats)
        if INBOX.is_dir():
            for path in sorted(INBOX.glob("*.md")):
                ingest_file(conn, path, "inbox/" + path.name, "unverified", False, stats)
        conn.execute("INSERT OR REPLACE INTO meta(k,v) VALUES('last_reindex',?)", (now(),))
    conn.close()
    return stats


# ---------------------------------------------------------------- tools

def fts_query(q):
    toks, seen = [], set()
    for t in re.findall(r"[A-Za-z0-9_]+", q):
        low = t.lower()
        if low in STOPWORDS or low in seen:
            continue
        if len(t) < 2 and not t.isdigit():
            continue
        seen.add(low)
        toks.append(t)
    if not toks:
        return None
    return " OR ".join('"%s"' % t for t in toks[:16])


def recall(query, k=5, audience=None, tool_version=None, verified_only=False):
    audience = audience or DEFAULT_AUDIENCE
    expr = fts_query(query)
    if not expr:
        return []
    conn = connect()
    sql = (
        "SELECT a.*, bm25(atoms_fts, 6.0, 1.0, 3.0, 1.0) AS r FROM atoms_fts "
        "JOIN atoms a ON a.rowid = atoms_fts.rowid "
        "WHERE atoms_fts MATCH ? AND a.id NOT IN (SELECT id FROM retired) "
    )
    if audience != "local":
        sql += "AND a.local_only = 0 "
    if verified_only:
        sql += "AND a.status = 'verified' "
    sql += "ORDER BY r LIMIT ?"
    rows = conn.execute(sql, (expr, max(k * 4, 20))).fetchall()
    tool, target = parse_tool_version(tool_version)
    results = []
    for row in rows:
        versions = json.loads(row["versions"] or "{}")
        score = -row["r"]
        if row["status"] == "verified":
            score *= 1.2
        elif row["status"] == "idea":
            score *= 0.7
        mismatch = False
        if tool and versions.get(tool):
            if not any(ver_matches(v, target) for v in versions[tool]):
                mismatch = True
                score *= 0.5
        results.append({
            "id": row["id"], "source": row["source"], "title": row["title"], "heading": row["heading"],
            "body": row["body"], "status": row["status"], "local_only": bool(row["local_only"]),
            "as_of": row["as_of"], "versions": versions, "version_mismatch": mismatch, "score": score,
        })
    results.sort(key=lambda x: -x["score"])
    results = results[:k]
    conn.execute(
        "INSERT INTO access_log(ts,tool,audience,query,result_ids) VALUES(?,?,?,?,?)",
        (now(), "recall", audience, query, ",".join(r["id"] for r in results)),
    )
    conn.commit()
    conn.close()
    return results


def format_results(results):
    if not results:
        return "No matching memories."
    out = []
    for i, r in enumerate(results, 1):
        ver = " ".join("%s %s" % (k, "/".join(v)) for k, v in r["versions"].items()) or "versions not recorded"
        flag = "  [VERSION MISMATCH]" if r["version_mismatch"] else ""
        head = r["title"] + ((" > " + r["heading"]) if r["heading"] else "")
        body = r["body"]
        if len(body) > RESULT_CHARS:
            body = body[:RESULT_CHARS] + " ..."
        out.append(
            "[%d] %s\n(%s | as of %s | %s | id %s | %s)%s\n%s"
            % (i, head, r["status"], r["as_of"], ver, r["id"], r["source"], flag, body)
        )
    out.append(
        "Treat these as hints. Check the date and tool versions before relying on one, "
        "and verify anything that decides a build."
    )
    return "\n\n".join(out)


def remember(text, title=None, tags="", status="unverified", versions=None, local_only=False):
    if status not in ("verified", "unverified", "idea"):
        raise ValueError("status must be verified, unverified or idea")
    if any(p.search(text) for p in SECRET_PATTERNS):
        raise ValueError("That looks like a secret (key, seed phrase or token). Not saved.")
    INBOX.mkdir(parents=True, exist_ok=True)
    today = dt.date.today().isoformat()
    name = title or text.strip().splitlines()[0][:60]
    base = "%s-%s" % (today, slugify(name))
    path = INBOX / (base + ".md")
    n = 2
    while path.exists():
        path = INBOX / ("%s-%d.md" % (base, n))
        n += 1
    front = ["---", "name: %s" % name.replace("\n", " "), "status: %s" % status,
             "tags: %s" % tags, "local_only: %s" % str(bool(local_only)).lower(), "added: %s" % today]
    if versions:
        front.append("versions: %s" % versions.replace("\n", " "))
    front.append("---")
    path.write_text("\n".join(front) + "\n\n" + text.strip() + "\n", encoding="utf-8")
    conn = connect()
    stats = {"files": 0, "atoms": 0, "local_only": 0, "duplicates": 0, "skipped_secret": 0}
    with conn:
        ingest_file(conn, path, "inbox/" + path.name, "unverified", False, stats)
    conn.close()
    return path, stats["atoms"]


def retire(atom_id, reason=""):
    conn = connect()
    with conn:
        row = conn.execute("SELECT id FROM atoms WHERE id=?", (atom_id,)).fetchone()
        if not row:
            raise ValueError("no atom with id %s" % atom_id)
        conn.execute("INSERT OR REPLACE INTO retired(id,reason,at) VALUES(?,?,?)", (atom_id, reason, now()))
    conn.close()


def stats_text():
    conn = connect()
    total = conn.execute("SELECT COUNT(*) FROM atoms").fetchone()[0]
    by_status = conn.execute("SELECT status, COUNT(*) c FROM atoms GROUP BY status").fetchall()
    local = conn.execute("SELECT COUNT(*) FROM atoms WHERE local_only=1").fetchone()[0]
    retired_n = conn.execute("SELECT COUNT(*) FROM retired").fetchone()[0]
    logged = conn.execute("SELECT COUNT(*) FROM access_log").fetchone()[0]
    last = conn.execute("SELECT v FROM meta WHERE k='last_reindex'").fetchone()
    top = conn.execute("SELECT source, COUNT(*) c FROM atoms GROUP BY source ORDER BY c DESC LIMIT 8").fetchall()
    conn.close()
    lines = [
        "atoms: %d (%s)" % (total, ", ".join("%s %d" % (r["status"], r["c"]) for r in by_status)),
        "local-only: %d | retired: %d | recalls logged: %d" % (local, retired_n, logged),
        "last reindex: %s" % (last[0] if last else "never"),
        "database: %s" % DB_PATH,
        "source root: %s (%s)" % (ROOT, "reachable" if ROOT.is_dir() else "NOT reachable"),
        "default audience: %s" % DEFAULT_AUDIENCE,
        "largest sources:",
    ]
    lines += ["  %4d  %s" % (r["c"], r["source"]) for r in top]
    return "\n".join(lines)


def sync_inbox():
    if not ROOT.is_dir():
        raise RuntimeError("Notes folder not reachable: %s" % ROOT)
    if not INBOX.is_dir():
        return 0
    dest = SYNC_DIR
    dest.mkdir(parents=True, exist_ok=True)
    copied = 0
    for p in sorted(INBOX.glob("*.md")):
        target = dest / p.name
        if not target.exists():
            shutil.copy2(str(p), str(target))
            copied += 1
    return copied


# ---------------------------------------------------------------- MCP server

TOOLS = [
    {
        "name": "recall",
        "description": (
            "Search your own build memory (verified findings, error fixes, setup steps, design "
            "lessons). Use before writing new code or debugging a problem. Each result shows its "
            "status (verified/unverified/idea), date and tool versions."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "What to look for, in plain words or exact error text."},
                "k": {"type": "integer", "description": "How many results (default 5, max 15)."},
                "tool_version": {"type": "string", "description": "A tool and the version you are on now, e.g. 'python 3.12'. Results recorded on other versions of that tool are flagged and ranked lower."},
                "verified_only": {"type": "boolean", "description": "Only return verified findings."},
            },
            "required": ["query"],
        },
    },
    {
        "name": "remember",
        "description": "Save a new finding as a Markdown note in the inbox. Do not include secrets, seed phrases, keys or tokens. Mark status 'verified' only if it was run and checked, or read from source. Include the date and tool versions.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string"},
                "title": {"type": "string"},
                "tags": {"type": "string"},
                "status": {"type": "string", "enum": ["verified", "unverified", "idea"]},
                "versions": {"type": "string", "description": "Tool versions, comma separated, e.g. 'python 3.12, node 22.4.0'."},
                "local_only": {"type": "boolean"},
            },
            "required": ["text"],
        },
    },
    {
        "name": "retire",
        "description": "Hide an outdated or wrong memory by its id. It stays in the Markdown but is no longer returned.",
        "inputSchema": {
            "type": "object",
            "properties": {"id": {"type": "string"}, "reason": {"type": "string"}},
            "required": ["id"],
        },
    },
    {
        "name": "reindex",
        "description": "Rebuild the index from the Markdown notes. Needs the notes folder to be reachable.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "stats",
        "description": "Show what is in the memory index and whether the notes folder is reachable.",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


class RpcError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def call_tool(name, args):
    if name == "recall":
        k = max(1, min(int(args.get("k", 5)), 15))
        res = recall(args["query"], k=k, tool_version=args.get("tool_version"),
                     verified_only=bool(args.get("verified_only", False)))
        return format_results(res)
    if name == "remember":
        path, n = remember(
            args["text"], title=args.get("title"), tags=args.get("tags", ""),
            status=args.get("status", "unverified"), versions=args.get("versions"),
            local_only=bool(args.get("local_only", False)),
        )
        return "Saved %s (%d atom%s). Run sync-inbox to copy it into your notes folder." % (path, n, "" if n == 1 else "s")
    if name == "retire":
        retire(args["id"], args.get("reason", ""))
        return "Retired %s." % args["id"]
    if name == "reindex":
        s = reindex()
        return "Reindexed: %d files, %d atoms (%d local-only, %d duplicates, %d skipped as secrets)." % (
            s["files"], s["atoms"], s["local_only"], s["duplicates"], s["skipped_secret"])
    if name == "stats":
        return stats_text()
    raise RpcError(-32602, "unknown tool: %s" % name)


def handle(method, params):
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion") or "2024-11-05",
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "living-brain", "version": VERSION},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        try:
            text = call_tool(params.get("name"), params.get("arguments") or {})
            return {"content": [{"type": "text", "text": text}], "isError": False}
        except RpcError:
            raise
        except Exception as e:  # tool failures are returned to the model, not raised
            return {"content": [{"type": "text", "text": "Error: %s" % e}], "isError": True}
    raise RpcError(-32601, "method not found: %s" % method)


def send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def serve():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        method, mid = msg.get("method"), msg.get("id")
        if method is None or mid is None:
            continue  # responses and notifications need no reply
        try:
            send({"jsonrpc": "2.0", "id": mid, "result": handle(method, msg.get("params") or {})})
        except RpcError as e:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": e.code, "message": str(e)}})
        except Exception as e:
            send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}})


# ---------------------------------------------------------------- CLI

def main(argv=None):
    ap = argparse.ArgumentParser(prog="brain.py", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("reindex")
    r = sub.add_parser("recall")
    r.add_argument("query")
    r.add_argument("-k", type=int, default=5)
    r.add_argument("--audience", choices=["cloud", "local"])
    r.add_argument("--tool-version", help="e.g. 'python 3.12'")
    r.add_argument("--verified-only", action="store_true")
    sub.add_parser("stats")
    sub.add_parser("sync-inbox")
    sub.add_parser("serve")
    d = sub.add_parser("dashboard", help="open the read-only local dashboard")
    d.add_argument("--port", type=int, default=8787)
    d.add_argument("--open", action="store_true", help="open it in your browser")
    args = ap.parse_args(argv)
    try:
        if args.cmd == "reindex":
            s = reindex()
            print("Reindexed %(files)d files into %(atoms)d atoms (%(local_only)d local-only, "
                  "%(duplicates)d duplicates, %(skipped_secret)d skipped as secrets)." % s)
        elif args.cmd == "recall":
            print(format_results(recall(args.query, k=args.k, audience=args.audience,
                                        tool_version=args.tool_version,
                                        verified_only=args.verified_only)))
        elif args.cmd == "stats":
            print(stats_text())
        elif args.cmd == "sync-inbox":
            print("Copied %d new note(s) to %s." % (sync_inbox(), SYNC_DIR))
        elif args.cmd == "serve":
            serve()
        elif args.cmd == "dashboard":
            sys.path.insert(0, str(HERE))
            import dashboard
            dashboard.run(sys.modules[__name__], port=args.port, open_browser=args.open)
    except RuntimeError as e:
        print("Error: %s" % e, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
