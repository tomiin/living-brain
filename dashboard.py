#!/usr/bin/env python3
"""Living Brain dashboard (Overview, Notes, Inbox, Activity, Graph, Charts).

A small read-only web page for looking inside your brain.db.
Runs only on this computer (127.0.0.1). Never writes to the brain, never
phones out, loads no outside scripts or fonts.

Start it with:   python3 brain.py dashboard --open
"""
import json
import re
import sqlite3
import threading
import webbrowser
from collections import Counter
from datetime import date, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

STALE_DAYS = 60
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}


# ------------------------------------------------------------------ data

class Data:
    def __init__(self, b):
        self.b = b

    def conn(self):
        p = Path(self.b.DB_PATH)
        if not p.exists():
            raise FileNotFoundError("No brain database at %s. Run: brain.py reindex" % p)
        c = sqlite3.connect("file:%s?mode=ro" % p, uri=True)
        c.row_factory = sqlite3.Row
        c.execute("PRAGMA query_only=ON")
        return c

    @staticmethod
    def cutoff():
        return (date.today() - timedelta(days=STALE_DAYS)).isoformat()

    def root_ok(self):
        try:
            return Path(self.b.ROOT).is_dir()
        except OSError:
            return False

    # -- helpers
    def _logged_ids(self, c):
        ids = Counter()
        try:
            for r in c.execute("SELECT result_ids FROM access_log WHERE result_ids != ''"):
                for i in r[0].split(","):
                    if i:
                        ids[i] += 1
        except sqlite3.DatabaseError:
            pass
        return ids

    def stats(self):
        c = self.conn()
        try:
            one = lambda sql, *a: c.execute(sql, a).fetchone()[0]
            total = one("SELECT COUNT(*) FROM atoms")
            by_status = {r[0]: r[1] for r in c.execute("SELECT status, COUNT(*) FROM atoms GROUP BY status")}
            retired = one("SELECT COUNT(*) FROM atoms WHERE id IN (SELECT id FROM retired)")
            ids = self._logged_ids(c)
            all_ids = [r[0] for r in c.execute("SELECT id FROM atoms WHERE id NOT IN (SELECT id FROM retired)")]
            never = sum(1 for i in all_ids if i not in ids)
            titles = {}
            top = []
            for i, n in ids.most_common(8):
                r = c.execute("SELECT title, heading, status FROM atoms WHERE id=?", (i,)).fetchone()
                if r:
                    top.append({"id": i, "count": n, "title": r["title"], "heading": r["heading"], "status": r["status"]})
            sources = [{"source": r[0], "count": r[1]} for r in c.execute(
                "SELECT source, COUNT(*) n FROM atoms GROUP BY source ORDER BY n DESC LIMIT 10")]
            meta = {r[0]: r[1] for r in c.execute("SELECT k, v FROM meta")}
            return {
                "total": total,
                "by_status": by_status,
                "local_only": one("SELECT COUNT(*) FROM atoms WHERE local_only=1"),
                "retired": retired,
                "undated": one("SELECT COUNT(*) FROM atoms WHERE as_of IS NULL OR as_of='undated'"),
                "stale": one("SELECT COUNT(*) FROM atoms WHERE as_of GLOB '[0-9][0-9][0-9][0-9]-*' AND as_of < ?", self.cutoff()),
                "stale_days": STALE_DAYS,
                "inbox": one("SELECT COUNT(*) FROM atoms WHERE source LIKE '%inbox/%'"),
                "files": one("SELECT COUNT(DISTINCT source) FROM atoms"),
                "never_recalled": never,
                "recalls": one("SELECT COUNT(*) FROM access_log WHERE tool='recall'"),
                "top_recalled": top,
                "top_sources": sources,
                "last_reindex": meta.get("last_reindex"),
                "db_path": str(self.b.DB_PATH),
                "root_path": str(self.b.ROOT),
                "root_reachable": self.root_ok(),
            }
        finally:
            c.close()

    def atoms(self, q):
        g = lambda k, d="": (q.get(k, [d])[0] or d)
        where, args, join = [], [], ""
        order = "a.as_of DESC, a.title"
        sel = "a.id, a.source, a.title, a.heading, a.status, a.local_only, a.as_of, substr(a.body,1,240) AS snip"
        text = g("q").strip()
        if text:
            expr = self.b.fts_query(text)
            if not expr:
                return {"total": 0, "items": []}
            join = "JOIN atoms_fts ON atoms_fts.rowid = a.rowid"
            where.append("atoms_fts MATCH ?")
            args.append(expr)
            sel += ", bm25(atoms_fts, 6.0, 1.0, 3.0, 1.0) AS r"
            order = "r"
        if g("status") in ("verified", "unverified", "idea"):
            where.append("a.status=?")
            args.append(g("status"))
        if g("source"):
            where.append("a.source=?")
            args.append(g("source"))
        if g("local") == "1":
            where.append("a.local_only=1")
        if g("undated") == "1":
            where.append("(a.as_of IS NULL OR a.as_of='undated')")
        if g("old") == "1":
            where.append("a.as_of GLOB '[0-9][0-9][0-9][0-9]-*' AND a.as_of < ?")
            args.append(self.cutoff())
        if g("folder"):
            if g("folder") == "(top level)":
                where.append("instr(a.source, '/') = 0")
            else:
                where.append("substr(a.source, 1, ?) = ?")
                args.extend([len(g("folder")) + 1, g("folder") + "/"])
        if g("inbox") == "1":
            where.append("a.source LIKE '%inbox/%'")
        ret = g("retired", "hide")
        if ret == "hide":
            where.append("a.id NOT IN (SELECT id FROM retired)")
        elif ret == "only":
            where.append("a.id IN (SELECT id FROM retired)")
        try:
            limit = max(1, min(200, int(g("limit", "50"))))
            offset = max(0, int(g("offset", "0")))
        except ValueError:
            limit, offset = 50, 0
        w = (" WHERE " + " AND ".join(where)) if where else ""
        c = self.conn()
        try:
            total = c.execute("SELECT COUNT(*) FROM atoms a %s%s" % (join, w), args).fetchone()[0]
            rows = c.execute("SELECT %s FROM atoms a %s%s ORDER BY %s LIMIT ? OFFSET ?" % (sel, join, w, order),
                             args + [limit, offset]).fetchall()
            items = [{k: r[k] for k in ("id", "source", "title", "heading", "status", "as_of")}
                     | {"local_only": bool(r["local_only"]), "snippet": r["snip"]} for r in rows]
            return {"total": total, "items": items, "limit": limit, "offset": offset}
        finally:
            c.close()

    def atom(self, aid):
        c = self.conn()
        try:
            r = c.execute("SELECT * FROM atoms WHERE id=?", (aid,)).fetchone()
            if not r:
                return None
            d = dict(r)
            d["local_only"] = bool(d["local_only"])
            try:
                d["versions"] = json.loads(d.get("versions") or "{}")
            except ValueError:
                d["versions"] = {}
            ret = c.execute("SELECT reason, at FROM retired WHERE id=?", (aid,)).fetchone()
            d["retired"] = dict(ret) if ret else None
            d["recalled"] = self._logged_ids(c).get(aid, 0)
            return d
        finally:
            c.close()

    def inbox(self):
        reachable = self.root_ok()
        synced_dir = Path(self.b.SYNC_DIR)
        try:
            synced_prefix = synced_dir.relative_to(Path(self.b.ROOT)).as_posix() + "/"
        except ValueError:
            synced_prefix = None
        synced_names = set()
        if reachable and synced_dir.is_dir():
            synced_names = {p.name for p in synced_dir.glob("*.md")}
        ssd = Path(self.b.INBOX)
        ssd_files = sorted(p.name for p in ssd.glob("*.md")) if ssd.is_dir() else []
        c = self.conn()
        try:
            rows = c.execute(
                "SELECT source, COUNT(*) n, MAX(as_of) as_of, MIN(title) title, MIN(status) status "
                "FROM atoms WHERE source LIKE '%inbox/%' GROUP BY source ORDER BY as_of DESC, source").fetchall()
        finally:
            c.close()
        items = []
        for r in rows:
            name = r["source"].rsplit("/", 1)[-1]
            if synced_prefix and r["source"].startswith(synced_prefix):
                synced = True
            elif reachable:
                synced = name in synced_names
            else:
                synced = None
            items.append({"source": r["source"], "name": name, "atoms": r["n"], "as_of": r["as_of"],
                          "title": r["title"], "status": r["status"], "synced": synced})
        unsynced = [n for n in ssd_files if reachable and n not in synced_names]
        return {"root_reachable": reachable, "ssd_files": len(ssd_files), "unsynced": unsynced, "items": items,
                "inbox_path": str(ssd), "sync_path": str(synced_dir)}

    def log(self):
        c = self.conn()
        try:
            rows = c.execute("SELECT rowid, ts, tool, audience, query, result_ids FROM access_log "
                             "ORDER BY rowid DESC LIMIT 200").fetchall()
            out = []
            for r in rows:
                ids = [i for i in (r["result_ids"] or "").split(",") if i]
                titles = []
                for i in ids[:3]:
                    a = c.execute("SELECT title, heading FROM atoms WHERE id=?", (i,)).fetchone()
                    if a:
                        titles.append(a["title"] + (" > " + a["heading"] if a["heading"] else ""))
                out.append({"ts": r["ts"], "tool": r["tool"], "audience": r["audience"],
                            "query": r["query"], "n": len(ids), "titles": titles})
            return {"items": out}
        finally:
            c.close()

    @staticmethod
    def _group(src):
        return src.split("/", 1)[0] if "/" in src else "(top level)"

    def graph(self):
        c = self.conn()
        try:
            rows = c.execute("SELECT id, source, status, body FROM atoms WHERE id NOT IN (SELECT id FROM retired)").fetchall()
            files = {}
            owner = {}
            for r in rows:
                f = files.setdefault(r["source"], {"n": 0, "st": Counter(), "text": []})
                f["n"] += 1
                f["st"][r["status"]] += 1
                f["text"].append(r["body"].lower())
                owner[r["id"]] = r["source"]
            hits = Counter()
            for i, n in self._logged_ids(c).items():
                if i in owner:
                    hits[owner[i]] += n
            names = {}
            for src in files:
                base = src.rsplit("/", 1)[-1]
                base = base[:-3] if base.lower().endswith(".md") else base
                if len(base) >= 8 and base.lower() not in ("readme", "index"):
                    names[src] = base.lower()
            edges = {}
            for a, f in files.items():
                blob = " ".join(f["text"])
                for b, nm in names.items():
                    if a != b and nm in blob:
                        edges[(a, b, "ref")] = 1
            co = Counter()
            for r in c.execute("SELECT result_ids FROM access_log WHERE result_ids != ''"):
                srcs = sorted({owner[i] for i in r[0].split(",") if i in owner})
                for x in range(len(srcs)):
                    for y in range(x + 1, len(srcs)):
                        co[(srcs[x], srcs[y])] += 1
            for (a, b), w in co.most_common(300):
                edges[(a, b, "co")] = w
            idx = {src: k for k, src in enumerate(sorted(files))}
            nodes = [{"id": idx[src], "source": src, "label": src.rsplit("/", 1)[-1], "n": f["n"],
                      "status": f["st"].most_common(1)[0][0], "group": self._group(src), "recalls": hits.get(src, 0)}
                     for src, f in files.items()]
            es = [{"a": idx[a], "b": idx[b], "type": t, "w": w} for (a, b, t), w in edges.items()]
            return {"nodes": nodes, "edges": es}
        finally:
            c.close()

    def charts(self):
        c = self.conn()
        try:
            rows = c.execute("SELECT source, status, as_of FROM atoms WHERE id NOT IN (SELECT id FROM retired)").fetchall()
            today = date.today()
            by_month, folders = Counter(), {}
            for r in rows:
                a = r["as_of"]
                ok = bool(a) and re.match(r"^\d{4}-\d{2}", a)
                by_month[a[:7] if ok else "undated"] += 1
                f = folders.setdefault(self._group(r["source"]), {"verified": 0, "unverified": 0, "idea": 0,
                                                                  "fresh": 0, "d60": 0, "older": 0, "undated": 0})
                f[r["status"]] = f.get(r["status"], 0) + 1
                if not ok:
                    f["undated"] += 1
                else:
                    try:
                        age = (today - date.fromisoformat(a[:10])).days
                    except ValueError:
                        f["undated"] += 1
                        continue
                    f["fresh" if age <= 14 else "d60" if age <= STALE_DAYS else "older"] += 1
            days = Counter()
            for r in c.execute("SELECT ts FROM access_log WHERE tool='recall'"):
                if r[0]:
                    days[r[0][:10]] += 1
            series = []
            for k in range(29, -1, -1):
                d = (today - timedelta(days=k)).isoformat()
                series.append({"day": d, "n": days.get(d, 0)})
            months = sorted(m for m in by_month if m != "undated")
            added = [{"month": m, "n": by_month[m]} for m in months]
            if by_month.get("undated"):
                added.append({"month": "undated", "n": by_month["undated"]})
            fl = [dict(folder=k, total=sum(v[x] for x in ("verified", "unverified", "idea")), **v)
                  for k, v in folders.items()]
            fl.sort(key=lambda x: -x["total"])
            return {"added": added, "recalls_by_day": series, "folders": fl[:14]}
        finally:
            c.close()


# ------------------------------------------------------------------ server

HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": ("default-src 'none'; script-src 'self' 'unsafe-inline'; "
                                "style-src 'unsafe-inline'; connect-src 'self'; base-uri 'none'; form-action 'none'"),
}


def make_handler(data):
    class H(BaseHTTPRequestHandler):
        server_version = "BrainDash/1"

        def log_message(self, *a):
            pass

        def _send(self, code, body, ctype):
            raw = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in HEADERS.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj), "application/json; charset=utf-8")

        def _host_ok(self):
            host = (self.headers.get("Host") or "").strip().lower()
            m = re.match(r"^(\[[^\]]+\]|[^:]+)(?::\d+)?$", host)
            return bool(m) and m.group(1) in ALLOWED_HOSTS

        def do_GET(self):
            if not self._host_ok():
                return self._send(403, "Forbidden", "text/plain")
            u = urlparse(self.path)
            q = parse_qs(u.query)
            try:
                if u.path in ("/", "/index.html"):
                    return self._send(200, PAGE, "text/html; charset=utf-8")
                if u.path == "/api/stats":
                    return self._json(data.stats())
                if u.path == "/api/atoms":
                    return self._json(data.atoms(q))
                if u.path == "/api/atom":
                    a = data.atom((q.get("id") or [""])[0])
                    return self._json(a, 200) if a else self._json({"error": "not found"}, 404)
                if u.path == "/api/inbox":
                    return self._json(data.inbox())
                if u.path == "/api/log":
                    return self._json(data.log())
                if u.path == "/api/graph":
                    return self._json(data.graph())
                if u.path == "/api/charts":
                    return self._json(data.charts())
            except FileNotFoundError as e:
                return self._json({"error": str(e)}, 503)
            except sqlite3.DatabaseError as e:
                return self._json({"error": "database: %s" % e}, 500)
            self._send(404, "Not found", "text/plain")

        def _no(self):
            self.send_response(405)
            self.send_header("Allow", "GET")
            self.send_header("Content-Length", "0")
            self.end_headers()

        do_POST = do_PUT = do_DELETE = do_PATCH = _no

    return H


def make_server(b, host="127.0.0.1", port=8787):
    if host != "127.0.0.1":
        raise ValueError("The dashboard only binds to 127.0.0.1")
    last = None
    for p in ([port] if port == 0 else range(port, port + 10)):
        try:
            return ThreadingHTTPServer((host, p), make_handler(Data(b)))
        except OSError as e:
            last = e
    raise RuntimeError("No free port near %d: %s" % (port, last))


def run(b, port=8787, open_browser=False):
    srv = make_server(b, "127.0.0.1", port)
    url = "http://127.0.0.1:%d/" % srv.server_address[1]
    print("Living Brain dashboard: %s" % url)
    print("Read-only. Only this computer can see it. Press Ctrl+C to stop.")
    if open_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        srv.server_close()


# ------------------------------------------------------------------ page

PAGE = r"""<!doctype html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Living Brain</title>
<style>
:root{--bg:#f6f5f1;--panel:#fff;--ink:#1d1f23;--mute:#5d636d;--line:#dcdad2;--accent:#1f5fbf;--ok:#17703a;--warn:#8a5a00;--idea:#5b3fa0;--bad:#a12626;--chip:#eeece5}
@media (prefers-color-scheme:dark){:root{--bg:#14161a;--panel:#1c1f25;--ink:#e8e9ec;--mute:#9aa0aa;--line:#2f333b;--accent:#7fb0ff;--ok:#5fd08a;--warn:#e8b34a;--idea:#b79cff;--bad:#ff8a8a;--chip:#272b33}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",system-ui,sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:16px}
header{display:flex;flex-wrap:wrap;gap:8px 16px;align-items:baseline;justify-content:space-between;margin-bottom:12px}
h1{font-size:22px;margin:0}
.sub{color:var(--mute);font-size:13px}
nav{display:flex;gap:4px;border-bottom:1px solid var(--line);margin-bottom:16px;overflow-x:auto}
nav button{background:none;border:0;border-bottom:3px solid transparent;color:var(--mute);padding:10px 14px;font:inherit;cursor:pointer;white-space:nowrap}
nav button[aria-selected=true]{color:var(--ink);border-bottom-color:var(--accent);font-weight:600}
button:focus-visible,input:focus-visible,select:focus-visible,a:focus-visible,.row:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:10px;margin-bottom:16px}
.card{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:12px 14px}
.num{font-size:28px;font-weight:650;line-height:1.1}
.lbl{color:var(--mute);font-size:13px}
button.card{text-align:left;font:inherit;color:inherit;cursor:pointer;width:100%}
button.card:hover{border-color:var(--accent)}
h2{font-size:16px;margin:20px 0 8px}
.chip{display:inline-block;font-size:12px;padding:1px 8px;border-radius:99px;background:var(--chip);border:1px solid var(--line);white-space:nowrap}
.chip.verified{color:var(--ok)}.chip.unverified{color:var(--warn)}.chip.idea{color:var(--idea)}.chip.local{color:var(--bad)}
.bar{display:flex;height:14px;border-radius:7px;overflow:hidden;border:1px solid var(--line);margin:8px 0}
.bar span{display:block;height:100%}
.bar .verified{background:var(--ok)}.bar .unverified{background:var(--warn)}.bar .idea{background:var(--idea)}
.legend{display:flex;flex-wrap:wrap;gap:6px 14px;font-size:13px;color:var(--mute)}
.list{display:flex;flex-direction:column;gap:6px}
.row{background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:9px 12px;cursor:pointer}
.row:hover{border-color:var(--accent)}
.row .t{font-weight:600}
.row .m{display:flex;flex-wrap:wrap;gap:4px 8px;align-items:center;font-size:12px;color:var(--mute);margin-top:2px}
.row .s{font-size:13px;color:var(--mute);margin-top:4px;overflow-wrap:anywhere}
.bars .r{display:grid;grid-template-columns:minmax(0,1fr) 40px;gap:8px;align-items:center;font-size:13px;margin:5px 0}
.bars .n{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.bars .b{height:8px;background:var(--accent);border-radius:4px;margin-top:3px}
.filters{display:flex;flex-wrap:wrap;gap:8px;margin-bottom:12px}
input[type=search],select{font:inherit;color:var(--ink);background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:8px 10px}
input[type=search]{flex:1 1 220px;min-width:0}
label.ck{display:flex;gap:6px;align-items:center;font-size:13px;color:var(--mute)}
.split{display:grid;grid-template-columns:1fr;gap:16px}
@media(min-width:860px){.split.on{grid-template-columns:1fr 1fr}}
.detail{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:14px;position:sticky;top:8px;max-height:85vh;overflow:auto}
.detail pre{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.5 ui-monospace,Menlo,monospace;margin:8px 0}
.detail .x{float:right}
.note{border-left:4px solid var(--warn);background:var(--panel);padding:8px 12px;border-radius:4px;margin-bottom:12px}
button.sm{font:inherit;font-size:13px;background:var(--chip);color:var(--ink);border:1px solid var(--line);border-radius:8px;padding:5px 10px;cursor:pointer}
table{width:100%;border-collapse:collapse;font-size:13px}
th,td{text-align:left;padding:6px 8px;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}
th{color:var(--mute);font-weight:600}
.tw{overflow-x:auto}
.chart svg,.gwrap svg{width:100%;height:auto;display:block}
.g3{display:block;width:100%;height:min(70vh,620px);min-height:340px;touch-action:none;cursor:grab;border-radius:8px}
.split.gsplit{grid-template-columns:1fr}@media(min-width:860px){.split.on.gsplit{grid-template-columns:2fr 1fr}}
.gwrap{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:8px}
svg text{fill:var(--mute);font:11px -apple-system,system-ui,sans-serif}
svg .gl{fill:var(--ink);font-size:10px;paint-order:stroke;stroke:var(--panel);stroke-width:3px}
svg .verified{fill:var(--ok)}svg .unverified{fill:var(--warn)}svg .idea{fill:var(--idea)}
svg .e-ref{stroke:var(--accent);stroke-opacity:.5;fill:none}
svg .e-co{stroke:var(--mute);stroke-opacity:.45;stroke-dasharray:3 3;fill:none}
svg .ax{stroke:var(--line)}
svg .b1{fill:var(--accent)}svg .a1{fill:var(--ok)}svg .a2{fill:var(--accent)}svg .a3{fill:var(--warn)}svg .a4{fill:var(--mute)}

/* ---------- HUD theme (switch with the button in the header) */
:root[data-theme=hud]{--bg:#03070c;--panel:rgba(6,18,30,.86);--ink:#d9f7ff;--mute:#7fb3c6;--line:#174555;--accent:#38d9ff;--ok:#3dffb4;--warn:#ffb547;--idea:#c79bff;--bad:#ff6b78;--chip:#0a2433;color-scheme:dark}
:root[data-theme=hud] body{background:
 radial-gradient(1200px 700px at 50% -10%,rgba(56,217,255,.14),transparent 60%),
 linear-gradient(rgba(56,217,255,.045) 1px,transparent 1px) 0 0/44px 44px,
 linear-gradient(90deg,rgba(56,217,255,.045) 1px,transparent 1px) 0 0/44px 44px,var(--bg);background-attachment:fixed}
:root[data-theme=hud] h1{font-family:ui-monospace,"SF Mono",Menlo,monospace;letter-spacing:.18em;text-transform:uppercase;font-size:20px;color:var(--accent);text-shadow:0 0 12px rgba(56,217,255,.55)}
:root[data-theme=hud] h1::before{content:"";display:inline-block;width:10px;height:10px;border-radius:50%;margin-right:10px;background:var(--accent);box-shadow:0 0 10px var(--accent),0 0 22px var(--accent);vertical-align:1px;animation:pulse 2.4s ease-in-out infinite}
:root[data-theme=hud] .lbl,:root[data-theme=hud] h2,:root[data-theme=hud] nav button,:root[data-theme=hud] .sub,:root[data-theme=hud] th,:root[data-theme=hud] .chip,:root[data-theme=hud] button.sm{font-family:ui-monospace,"SF Mono",Menlo,monospace;letter-spacing:.06em}
:root[data-theme=hud] h2,:root[data-theme=hud] .lbl,:root[data-theme=hud] nav button,:root[data-theme=hud] th{text-transform:uppercase}
:root[data-theme=hud] h2{color:var(--accent);font-size:13px;letter-spacing:.16em}
:root[data-theme=hud] .card,:root[data-theme=hud] .row,:root[data-theme=hud] .detail,:root[data-theme=hud] .gwrap,:root[data-theme=hud] .note{position:relative;border-color:rgba(56,217,255,.22);border-radius:4px;box-shadow:inset 0 0 24px rgba(56,217,255,.05),0 0 18px rgba(0,0,0,.35);backdrop-filter:blur(2px)}
:root[data-theme=hud] .card::after,:root[data-theme=hud] .row::after,:root[data-theme=hud] .detail::after,:root[data-theme=hud] .gwrap::after{content:"";position:absolute;inset:-1px;pointer-events:none;
 background:linear-gradient(var(--accent),var(--accent)) 0 0/12px 2px,linear-gradient(var(--accent),var(--accent)) 0 0/2px 12px,
 linear-gradient(var(--accent),var(--accent)) 100% 0/12px 2px,linear-gradient(var(--accent),var(--accent)) 100% 0/2px 12px,
 linear-gradient(var(--accent),var(--accent)) 0 100%/12px 2px,linear-gradient(var(--accent),var(--accent)) 0 100%/2px 12px,
 linear-gradient(var(--accent),var(--accent)) 100% 100%/12px 2px,linear-gradient(var(--accent),var(--accent)) 100% 100%/2px 12px;background-repeat:no-repeat;opacity:.85}
:root[data-theme=hud] .num{font-family:ui-monospace,"SF Mono",Menlo,monospace;color:var(--accent);text-shadow:0 0 14px rgba(56,217,255,.5);font-weight:600}
:root[data-theme=hud] button.card:hover,:root[data-theme=hud] .row:hover{border-color:var(--accent);box-shadow:inset 0 0 24px rgba(56,217,255,.1),0 0 16px rgba(56,217,255,.25)}
:root[data-theme=hud] nav{border-bottom-color:rgba(56,217,255,.25)}
:root[data-theme=hud] nav button[aria-selected=true]{color:var(--accent);text-shadow:0 0 10px rgba(56,217,255,.6);box-shadow:0 6px 12px -8px var(--accent)}
:root[data-theme=hud] .bars .b,:root[data-theme=hud] .bar span{box-shadow:0 0 10px currentColor}
:root[data-theme=hud] .bars .b{background:linear-gradient(90deg,rgba(56,217,255,.35),var(--accent));color:var(--accent)}
:root[data-theme=hud] input[type=search],:root[data-theme=hud] select{border-radius:4px;border-color:rgba(56,217,255,.3);background:rgba(4,14,24,.9)}
:root[data-theme=hud] svg rect{filter:drop-shadow(0 0 4px rgba(56,217,255,.35))}
:root[data-theme=hud] .detail pre{color:#cfeffa}
:root[data-theme=hud] footer{font-family:ui-monospace,"SF Mono",Menlo,monospace}
.brainc{display:block;width:100%;height:min(48vh,420px);min-height:240px;touch-action:manipulation}
.hudonly{display:none}:root[data-theme=hud] .hudonly{display:inline-block}
.hright{display:flex;flex-wrap:wrap;gap:8px 12px;align-items:center;justify-content:flex-end}
.reactor{display:flex;flex-wrap:wrap;gap:16px 28px;align-items:center}
.reactor svg{width:min(260px,100%);height:auto;flex:0 0 auto}
.reactor .rl{display:flex;flex-direction:column;gap:8px;min-width:180px;flex:1 1 180px}
.reactor .rl div{display:flex;justify-content:space-between;gap:12px;border-bottom:1px dashed var(--line);padding-bottom:4px;font-family:ui-monospace,"SF Mono",Menlo,monospace;font-size:13px}
.reactor .ticks{transform-origin:130px 130px;animation:spin 80s linear infinite}
.reactor .ticks2{transform-origin:130px 130px;animation:spin 50s linear infinite reverse}
.reactor text{fill:var(--mute);font-family:ui-monospace,"SF Mono",Menlo,monospace}
.reactor .big{fill:var(--accent);font-size:40px;font-weight:600;filter:drop-shadow(0 0 8px rgba(56,217,255,.6))}
@keyframes spin{to{transform:rotate(360deg)}}
@keyframes pulse{50%{opacity:.45}}
@media (prefers-reduced-motion:reduce){.reactor .ticks,.reactor .ticks2,:root[data-theme=hud] h1::before{animation:none}}
footer{margin-top:28px;color:var(--mute);font-size:12px}
.empty{color:var(--mute);padding:16px 0}
</style></head><body><div class="wrap">
<header><h1>Living Brain</h1><div class="hright"><span class="sub" id="hdr">Loading...</span><button class="sm hudonly" id="soundBtn" type="button" aria-pressed="true">Sound on</button><button class="sm" id="themeBtn" type="button" aria-pressed="false">HUD mode</button></div></header>
<nav role="tablist" id="tabs"></nav>
<main id="main"></main>
<footer>Read-only view of your local brain. It runs only on this computer, changes nothing, and loads nothing from the internet.
It shows everything, including local-only notes, so do not share your screen or screenshots of it carelessly.</footer>
</div>
<script>
"use strict";
var $=function(s){return document.querySelector(s)};
function h(tag,attrs,kids){var e=document.createElement(tag);attrs=attrs||{};
 Object.keys(attrs).forEach(function(k){var v=attrs[k];if(v===null||v===undefined||v===false)return;
  if(k==="class")e.className=v;else if(k.indexOf("on")===0)e.addEventListener(k.slice(2),v);else e.setAttribute(k,v===true?"":v)});
 (kids||[]).forEach(function(c){if(c===null||c===undefined||c===false)return;e.appendChild(typeof c==="string"||typeof c==="number"?document.createTextNode(String(c)):c)});return e}
function api(p){return fetch(p).then(function(r){return r.json().then(function(j){if(!r.ok)throw new Error(j.error||r.status);return j})})}
function clear(e){while(e.firstChild)e.removeChild(e.firstChild)}
function chip(text,cls){return h("span",{class:"chip "+(cls||"")},[text])}
function sChip(s){return chip(s,s)}
function fmt(ts){return ts?String(ts).replace("T"," ").replace(/\+00:00|Z$/," UTC"):"never"}
function err(e){return h("div",{class:"note",role:"alert"},[String(e.message||e)])}

var TABS=[["overview","Overview"],["notes","Notes"],["inbox","Inbox"],["activity","Activity"],["graph","Graph"],["charts","Charts"]];
var state={tab:"overview",filters:{},sel:null};
function tabs(){var n=$("#tabs");clear(n);TABS.forEach(function(t){
 n.appendChild(h("button",{role:"tab","aria-selected":String(state.tab===t[0]),onclick:function(){go(t[0])}},[t[1]]))})}
function go(tab,filters){state.tab=tab;if(filters!==undefined){state.filters=filters;state.sel=null}tabs();render()}
function render(){var m=$("#main");clear(m);m.appendChild(h("div",{class:"empty"},["Loading..."]));
 var f={overview:overview,notes:notes,inbox:inbox,activity:activity,graph:graph,charts:charts}[state.tab];
 f(m).catch(function(e){clear(m);m.appendChild(err(e))})}

function overview(m){return api("/api/stats").then(function(s){
 $("#hdr").textContent=s.total+" notes from "+s.files+" files. Last reindex: "+fmt(s.last_reindex)+".";
 clear(m);
 if(!s.root_reachable)m.appendChild(h("div",{class:"note"},["The notes folder is not reachable at "+s.root_path+". Search still works; reindex and sync need it."]));
 var st=s.by_status,tot=Math.max(1,s.total);
 var bar=h("div",{class:"bar",role:"img","aria-label":"Notes by status"},
  ["verified","unverified","idea"].map(function(k){return h("span",{class:k,style:"width:"+(100*(st[k]||0)/tot)+"%"})}));
 var leg=h("div",{class:"legend"},["verified","unverified","idea"].map(function(k){return h("span",{},[sChip(k)," "+(st[k]||0)])}));
 if(isHud()){var bh=h("div",{style:"margin-bottom:12px"});m.appendChild(bh);api("/api/charts").then(function(ch){bh.appendChild(brainCard(s,ch))}).catch(function(){});m.appendChild(reactor(s))}else m.appendChild(h("div",{class:"card"},[h("div",{class:"lbl"},["What the brain holds"]),h("div",{class:"num"},[s.total]),bar,leg]));
 function tile(n,l,filters){return h("button",{class:"card",onclick:function(){go("notes",filters)}},[h("div",{class:"num"},[n]),h("div",{class:"lbl"},[l])])}
 m.appendChild(h("h2",{},["Needs attention (click to see them)"]));
 m.appendChild(h("div",{class:"grid"},[
  tile(s.undated,"undated: no date to judge freshness",{undated:"1"}),
  tile(s.stale,"older than "+s.stale_days+" days",{old:"1"}),
  tile(st.unverified||0,"unverified: not yet tested",{status:"unverified"}),
  tile(s.inbox,"from the inbox (new captures)",{inbox:"1"}),
  tile(s.local_only,"local-only (never sent to cloud models)",{local:"1"}),
  tile(s.retired,"retired (hidden from search)",{retired:"only"})]));
 m.appendChild(h("h2",{},["Use"]));
 m.appendChild(h("div",{class:"grid"},[
  h("div",{class:"card"},[h("div",{class:"num"},[s.recalls]),h("div",{class:"lbl"},["recalls so far"])]),
  h("div",{class:"card"},[h("div",{class:"num"},[s.never_recalled]),h("div",{class:"lbl"},["notes never returned by a recall"])])]));
 var two=h("div",{class:"grid",style:"grid-template-columns:repeat(auto-fit,minmax(280px,1fr))"});
 var top=h("div",{class:"card bars"},[h("div",{class:"lbl"},["Most recalled"])]);
 if(!s.top_recalled.length)top.appendChild(h("div",{class:"empty"},["No recalls logged yet."]));
 var mx=Math.max.apply(null,[1].concat(s.top_recalled.map(function(x){return x.count})));
 s.top_recalled.forEach(function(x){top.appendChild(h("div",{class:"r"},[h("div",{},[h("div",{class:"n",title:x.title},[x.title+(x.heading?" > "+x.heading:"")]),h("div",{class:"b",style:"width:"+(100*x.count/mx)+"%"})]),h("div",{},[x.count])]))});
 var src=h("div",{class:"card bars"},[h("div",{class:"lbl"},["Biggest files (click to filter)"])]);
 var ms=Math.max.apply(null,[1].concat(s.top_sources.map(function(x){return x.count})));
 s.top_sources.forEach(function(x){var r=h("div",{class:"r",style:"cursor:pointer",tabindex:"0",role:"button",onclick:function(){go("notes",{source:x.source})},
   onkeydown:function(e){if(e.key==="Enter")go("notes",{source:x.source})}},[h("div",{},[h("div",{class:"n",title:x.source},[x.source]),h("div",{class:"b",style:"width:"+(100*x.count/ms)+"%"})]),h("div",{},[x.count])]);src.appendChild(r)});
 two.appendChild(top);two.appendChild(src);m.appendChild(two);
 m.appendChild(h("h2",{},["Where things live"]));
 m.appendChild(h("div",{class:"sub"},["Index: "+s.db_path+"  |  Notes: "+s.root_path+(s.root_reachable?"":" (not reachable)")]));
})}

function noteRow(a){var meta=[sChip(a.status)];if(a.local_only)meta.push(chip("local-only","local"));
 meta.push(h("span",{},[a.as_of||"undated"]));meta.push(h("span",{},[a.source]));
 var open=function(){state.sel=a.id;showDetail(a.id)};
 return h("div",{class:"row",tabindex:"0",role:"button",onclick:open,onkeydown:function(e){if(e.key==="Enter")open()}},
  [h("div",{class:"t"},[a.title+(a.heading?" > "+a.heading:"")]),h("div",{class:"m"},meta),h("div",{class:"s"},[a.snippet])])}

var offset=0;
function notes(m){var f=state.filters;clear(m);
 var q=h("input",{type:"search",placeholder:"Search the brain (same search the models use)",value:f.q||"","aria-label":"Search"});
 var st=h("select",{"aria-label":"Status"},[["","Any status"],["verified","Verified"],["unverified","Unverified"],["idea","Idea"]].map(function(o){return h("option",{value:o[0],selected:(f.status||"")===o[0]},[o[1]])}));
 function ck(key,label){var c=h("input",{type:"checkbox",checked:f[key]==="1"});c.addEventListener("change",function(){f[key]=c.checked?"1":"";offset=0;load()});return h("label",{class:"ck"},[c,label])}
 var rt=h("select",{"aria-label":"Retired notes"},[["hide","Hide retired"],["show","Show retired"],["only","Only retired"]].map(function(o){return h("option",{value:o[0],selected:(f.retired||"hide")===o[0]},[o[1]])}));
 var timer;q.addEventListener("input",function(){clearTimeout(timer);timer=setTimeout(function(){f.q=q.value;offset=0;load()},250)});
 st.addEventListener("change",function(){f.status=st.value;offset=0;load()});
 rt.addEventListener("change",function(){f.retired=rt.value;offset=0;load()});
 m.appendChild(h("div",{class:"filters"},[q,st,rt,ck("undated","undated"),ck("old","old"),ck("local","local-only"),ck("inbox","inbox")]));
 if(f.folder)m.appendChild(h("div",{class:"filters"},[chip("folder: "+f.folder),h("button",{class:"sm",onclick:function(){f.folder="";load()}},["clear folder filter"])]));
 if(f.source)m.appendChild(h("div",{class:"filters"},[chip("file: "+f.source),h("button",{class:"sm",onclick:function(){f.source="";load()}},["clear file filter"])]));
 var split=h("div",{class:"split"}),left=h("div",{}),right=h("div",{});split.appendChild(left);split.appendChild(right);m.appendChild(split);
 function load(){var p=new URLSearchParams();Object.keys(f).forEach(function(k){if(f[k])p.set(k,f[k])});p.set("limit","50");p.set("offset",String(offset));
  return api("/api/atoms?"+p).then(function(r){clear(left);
   left.appendChild(h("div",{class:"sub",style:"margin-bottom:8px"},[r.total+" matching note"+(r.total===1?"":"s")+(f.q?", best match first":", newest first")]));
   if(!r.items.length)left.appendChild(h("div",{class:"empty"},["Nothing matches."]));
   var l=h("div",{class:"list"});r.items.forEach(function(a){l.appendChild(noteRow(a))});left.appendChild(l);
   var nav=h("div",{class:"filters",style:"margin-top:10px"});
   if(offset>0)nav.appendChild(h("button",{class:"sm",onclick:function(){offset=Math.max(0,offset-50);load()}},["Previous"]));
   if(offset+50<r.total)nav.appendChild(h("button",{class:"sm",onclick:function(){offset+=50;load()}},["Next"]));
   left.appendChild(nav)}).catch(function(e){clear(left);left.appendChild(err(e))})}
 window.showDetail=function(id){split.className="split on";clear(right);
  api("/api/atom?id="+encodeURIComponent(id)).then(function(a){
   var meta=[sChip(a.status)];if(a.local_only)meta.push(chip("local-only","local"));if(a.retired)meta.push(chip("retired","local"));
   var vs=a.versions&&Object.keys(a.versions).map(function(k){return k+": "+a.versions[k].join(", ")}).join(" | ");
   right.appendChild(h("div",{class:"detail"},[
    h("button",{class:"sm x",onclick:function(){split.className="split";clear(right)}},["Close"]),
    h("div",{class:"t",style:"font-weight:650"},[a.title+(a.heading?" > "+a.heading:"")]),
    h("div",{class:"m sub",style:"margin:4px 0"},meta.concat([h("span",{},[" as of "+(a.as_of||"undated")])])),
    h("div",{class:"sub"},["File: "+a.source]),
    vs?h("div",{class:"sub"},["Versions mentioned: "+vs]):null,
    h("div",{class:"sub"},["Returned by recall "+a.recalled+" time"+(a.recalled===1?"":"s")+". ID "+a.id]),
    a.retired?h("div",{class:"note"},["Retired"+(a.retired.reason?": "+a.retired.reason:"")]):null,
    h("pre",{},[a.body])]))}).catch(function(e){right.appendChild(err(e))})};
 if(state.sel)showDetail(state.sel);
 return load()}

function inbox(m){return api("/api/inbox").then(function(r){clear(m);
 if(!r.root_reachable)m.appendChild(h("div",{class:"note"},["The notes folder is not reachable, so sync status is unknown."]));
 m.appendChild(h("div",{class:"grid"},[
  h("div",{class:"card"},[h("div",{class:"num"},[r.ssd_files]),h("div",{class:"lbl"},["note files in the inbox ("+r.inbox_path+")"])]),
  h("div",{class:"card"},[h("div",{class:"num"},[r.unsynced.length]),h("div",{class:"lbl"},["not yet copied to the notes folder"])])]));
 if(r.unsynced.length){m.appendChild(h("div",{class:"note"},["Waiting to sync: "+r.unsynced.join(", ")+". To sync, run: python3 brain.py sync-inbox  then  reindex."]))}
 else if(r.root_reachable)m.appendChild(h("div",{class:"sub"},["Everything captured is already in the notes folder."]));
 m.appendChild(h("h2",{},["Captured notes in the index"]));
 if(!r.items.length){m.appendChild(h("div",{class:"empty"},["Nothing from the inbox is indexed."]));return}
 var l=h("div",{class:"list"});
 r.items.forEach(function(i){var sy=i.synced===true?chip("synced"):i.synced===false?chip("not synced","local"):chip("sync unknown");
  l.appendChild(h("div",{class:"row",tabindex:"0",role:"button",onclick:function(){go("notes",{source:i.source})},onkeydown:function(e){if(e.key==="Enter")go("notes",{source:i.source})}},
   [h("div",{class:"t"},[i.title||i.name]),h("div",{class:"m"},[sChip(i.status),sy,h("span",{},[i.as_of||"undated"]),h("span",{},[i.atoms+" part"+(i.atoms===1?"":"s")]),h("span",{},[i.name])])]))});
 m.appendChild(l)})}

function activity(m){return api("/api/log").then(function(r){clear(m);
 m.appendChild(h("div",{class:"sub",style:"margin-bottom:8px"},["Last "+r.items.length+" lookups by any model. Newest first."]));
 if(!r.items.length){m.appendChild(h("div",{class:"empty"},["No activity logged yet."]));return}
 var rows=r.items.map(function(i){return h("tr",{},[h("td",{},[fmt(i.ts)]),h("td",{},[i.tool]),h("td",{},[i.audience]),h("td",{},[i.query]),h("td",{},[String(i.n)]),h("td",{},[i.titles.join("; ")])])});
 m.appendChild(h("div",{class:"tw"},[h("table",{},[h("thead",{},[h("tr",{},["When","Tool","Audience","Query","Hits","Top results"].map(function(x){return h("th",{},[x])}))]),h("tbody",{},rows)])]))})}

var NS="http://www.w3.org/2000/svg";
function sv(tag,attrs,kids){var e=document.createElementNS(NS,tag);attrs=attrs||{};
 Object.keys(attrs).forEach(function(k){if(attrs[k]!==null&&attrs[k]!==undefined)e.setAttribute(k,String(attrs[k]))});
 (kids||[]).forEach(function(c){e.appendChild(typeof c==="string"?document.createTextNode(c):c)});return e}

function layout3(nodes,edges){var n=nodes.length,i,j,k,ga=Math.PI*(3-Math.sqrt(5));
 nodes.forEach(function(d,ix){var y=1-2*(ix+.5)/Math.max(1,n),r=Math.sqrt(1-y*y);d.x=Math.cos(ga*ix)*r*100;d.y=y*100;d.z=Math.sin(ga*ix)*r*100;d.vx=d.vy=d.vz=0});
 for(k=0;k<360;k++){var t=1-k/360;
  for(i=0;i<n;i++)for(j=i+1;j<n;j++){var a=nodes[i],b=nodes[j],dx=a.x-b.x,dy=a.y-b.y,dz=a.z-b.z,d2=dx*dx+dy*dy+dz*dz+.01,d=Math.sqrt(d2),f=2600/d2;
   a.vx+=dx/d*f;a.vy+=dy/d*f;a.vz+=dz/d*f;b.vx-=dx/d*f;b.vy-=dy/d*f;b.vz-=dz/d*f}
  edges.forEach(function(e){var a=nodes[e.a],b=nodes[e.b],dx=b.x-a.x,dy=b.y-a.y,dz=b.z-a.z,d=Math.sqrt(dx*dx+dy*dy+dz*dz)+.01,f=(d-45)*.014*Math.min(3,1+Math.log(1+e.w));
   a.vx+=dx/d*f;a.vy+=dy/d*f;a.vz+=dz/d*f;b.vx-=dx/d*f;b.vy-=dy/d*f;b.vz-=dz/d*f});
  nodes.forEach(function(d){d.vx-=d.x*.004;d.vy-=d.y*.004;d.vz-=d.z*.004;
   var sp=Math.sqrt(d.vx*d.vx+d.vy*d.vy+d.vz*d.vz),mx=7*t+.4;if(sp>mx){d.vx*=mx/sp;d.vy*=mx/sp;d.vz*=mx/sp}
   d.x+=d.vx;d.y+=d.vy;d.z+=d.vz;d.vx*=.6;d.vy*=.6;d.vz*=.6})}
 var cx=0,cy=0,cz=0;nodes.forEach(function(d){cx+=d.x;cy+=d.y;cz+=d.z});cx/=n;cy/=n;cz/=n;
 var mr=1;nodes.forEach(function(d){d.x-=cx;d.y-=cy;d.z-=cz;mr=Math.max(mr,Math.sqrt(d.x*d.x+d.y*d.y+d.z*d.z))});
 nodes.forEach(function(d){d.x/=mr;d.y/=mr;d.z/=mr;d.r=3.5+Math.sqrt(d.n)*1.7})}

function graph(m){return api("/api/graph").then(function(g){clear(m);
 if(!g.nodes.length){m.appendChild(h("div",{class:"empty"},["Nothing indexed yet."]));return}
 layout3(g.nodes,g.edges);
 var nodes=g.nodes,adj={};nodes.forEach(function(d){adj[d.id]=[]});
 g.edges.forEach(function(e){adj[e.a].push({id:e.b,type:e.type,w:e.w});adj[e.b].push({id:e.a,type:e.type,w:e.w})});
 var reduce=window.matchMedia&&window.matchMedia("(prefers-reduced-motion: reduce)").matches;
 var S={ry:.6,rx:-.35,zoom:1,auto:!reduce,labels:"smart",ref:true,co:true,hover:null,sel:null,vy:0,vx:0,drag:false,dirty:true,find:""};
 var byId={};nodes.forEach(function(d){byId[d.id]=d});

 m.appendChild(h("div",{class:"sub",style:"margin-bottom:8px"},["Drag to turn it around. Scroll or use + / - to zoom. Click a circle to highlight what it connects to. Solid blue lines: one file mentions another by name. Dashed gray lines: models got both files in the same lookup."]));
 var autoBtn=h("button",{class:"sm","aria-pressed":String(S.auto)},[S.auto?"Pause rotation":"Rotate"]);
 autoBtn.addEventListener("click",function(){S.auto=!S.auto;autoBtn.textContent=S.auto?"Pause rotation":"Rotate";autoBtn.setAttribute("aria-pressed",String(S.auto));kick()});
 var reset=h("button",{class:"sm"},["Reset view"]);reset.addEventListener("click",function(){S.ry=.6;S.rx=-.35;S.zoom=1;S.vx=S.vy=0;kick()});
 var zin=h("button",{class:"sm","aria-label":"Zoom in"},["+"]),zout=h("button",{class:"sm","aria-label":"Zoom out"},["-"]);
 zin.addEventListener("click",function(){S.zoom=Math.min(4,S.zoom*1.25);kick()});zout.addEventListener("click",function(){S.zoom=Math.max(.4,S.zoom/1.25);kick()});
 var lab=h("select",{"aria-label":"Labels"},[["smart","Labels: key files"],["all","Labels: all files"],["none","Labels: off"]].map(function(o){return h("option",{value:o[0]},[o[1]])}));
 lab.addEventListener("change",function(){S.labels=lab.value;kick()});
 function ck(key,label){var c=h("input",{type:"checkbox",checked:true});c.addEventListener("change",function(){S[key]=c.checked;kick()});return h("label",{class:"ck"},[c,label])}
 var find=h("input",{type:"search",placeholder:"Find a file...","aria-label":"Find a file",style:"flex:1 1 160px;min-width:0"});
 find.addEventListener("input",function(){S.find=find.value.trim().toLowerCase();kick()});
 find.addEventListener("keydown",function(e){if(e.key==="Enter"&&S.find){var f=nodes.filter(function(d){return d.source.toLowerCase().indexOf(S.find)>=0})[0];if(f)select(f.id)}});
 m.appendChild(h("div",{class:"filters"},[autoBtn,reset,zout,zin,lab,find]));
 m.appendChild(h("div",{class:"filters"},[ck("ref","mentions"),ck("co","looked up together"),h("span",{class:"legend"},[sChip("verified"),sChip("unverified"),sChip("idea")])]));

 var cv=h("canvas",{class:"g3",tabindex:"0",role:"img","aria-label":"Rotatable 3D graph of files and their connections. Use arrow keys to turn, plus and minus to zoom. The list beside it describes the selected file."});
 var panel=h("div",{class:"detail",style:"position:static;max-height:none"});
 var split=h("div",{class:"split on gsplit"},[h("div",{class:"gwrap"},[cv]),panel]);m.appendChild(split);
 var iso=nodes.filter(function(d){return adj[d.id].length===0}).length;
 m.appendChild(h("div",{class:"sub",style:"margin-top:8px"},[nodes.length+" files, "+g.edges.length+" connections. "+iso+" files are not connected to anything yet (faded)."]));

 var ctx=cv.getContext("2d"),W=0,H=0,dpr=1,P=[];
 function css(n){return getComputedStyle(document.documentElement).getPropertyValue(n).trim()}
 function size(){var r=cv.getBoundingClientRect();dpr=window.devicePixelRatio||1;W=Math.max(200,r.width);H=Math.max(260,r.height);cv.width=W*dpr;cv.height=H*dpr;kick()}
 function project(){var cy=Math.cos(S.ry),sy=Math.sin(S.ry),cx=Math.cos(S.rx),sx=Math.sin(S.rx),sc=Math.min(W,H)*.40*S.zoom;P=[];
  nodes.forEach(function(d){var x=d.x*cy+d.z*sy,z=-d.x*sy+d.z*cy,y=d.y*cx-z*sx;z=d.y*sx+z*cx;var k=3/(3+z*1.2);
   d.px=W/2+x*sc*k;d.py=H/2+y*sc*k;d.pz=z;d.k=k;d.pr=d.r*k*Math.min(1.4,.6+S.zoom*.5)});
  P=nodes.slice().sort(function(a,b){return b.pz-a.pz})}
 function active(d){var focus=S.sel!==null?S.sel:S.hover;
  var match=S.find&&d.source.toLowerCase().indexOf(S.find)>=0;
  if(focus===null)return S.find?(match?2:0):1;
  if(d.id===focus)return 2;
  for(var i=0;i<adj[focus].length;i++)if(adj[focus][i].id===d.id)return 1.5;return match?2:0}
 function draw(){if(isHud())return drawHud();project();var c=ctx;c.setTransform(dpr,0,0,dpr,0,0);c.clearRect(0,0,W,H);
  var col={verified:css("--ok"),unverified:css("--warn"),idea:css("--idea")},acc=css("--accent"),mute=css("--mute"),ink=css("--ink"),panelc=css("--panel");
  var focus=S.sel!==null?S.sel:S.hover,hud=isHud();
  if(hud){var mr=Math.min(W,H)*.46;c.strokeStyle=acc;c.lineWidth=1;c.setLineDash([]);
   [.3,.55,.8,1].forEach(function(f,i){c.globalAlpha=i===3?.22:.09;c.beginPath();c.arc(W/2,H/2,mr*f,0,6.2832);c.stroke()});
   c.globalAlpha=.08;c.beginPath();c.moveTo(W/2-mr,H/2);c.lineTo(W/2+mr,H/2);c.moveTo(W/2,H/2-mr);c.lineTo(W/2,H/2+mr);c.stroke();
   c.globalAlpha=.5;for(var q=0;q<36;q++){var an=q*Math.PI/18+S.ry*.5,r0=mr*(q%3?.97:.93);c.beginPath();c.moveTo(W/2+Math.cos(an)*r0,H/2+Math.sin(an)*r0);c.lineTo(W/2+Math.cos(an)*mr,H/2+Math.sin(an)*mr);c.stroke()}}
  g.edges.forEach(function(e){if(!S[e.type])return;var a=byId[e.a],b=byId[e.b];
   var on=focus!==null&&(e.a===focus||e.b===focus);var dep=1-Math.max(0,Math.min(1,((a.pz+b.pz)/2+1)/2))*.6;
   c.globalAlpha=focus===null?.55*dep:(on?.95:.06);c.strokeStyle=e.type==="ref"?acc:mute;c.lineWidth=(e.type==="co"?Math.min(3.5,1+Math.log(1+e.w)):1.4)*(on?1.6:1);
   c.setLineDash(e.type==="co"?[4,4]:[]);c.beginPath();c.moveTo(a.px,a.py);c.lineTo(b.px,b.py);c.stroke()});
  c.setLineDash([]);
  P.forEach(function(d){var a=active(d),linked=adj[d.id].length>0,dep=1-Math.max(0,Math.min(1,(d.pz+1)/2))*.5;
   c.globalAlpha=(a===0?.12:(linked?1:.55))*(a?1:1)*(a===0?1:dep+.2>1?1:dep+.2);
   c.fillStyle=col[d.status]||mute;if(hud&&a>0){c.shadowColor=c.fillStyle;c.shadowBlur=a===2?22:10}
   c.beginPath();c.arc(d.px,d.py,d.pr*(a===2?1.35:1),0,6.2832);c.fill();c.shadowBlur=0;
   c.lineWidth=a===2?3:1.5;c.strokeStyle=a===2?ink:(hud?"rgba(3,7,12,.9)":panelc);c.stroke()});
  c.globalAlpha=1;c.font=hud?"11px ui-monospace,Menlo,monospace":"12px -apple-system,system-ui,sans-serif";c.textBaseline="middle";
  var boxes=[];function free(x,y,w,hh){for(var i=0;i<boxes.length;i++){var b=boxes[i];if(x<b[0]+b[2]&&x+w>b[0]&&y<b[1]+b[3]&&y+hh>b[1])return false}return true}
  var order=P.slice().reverse();order.sort(function(a,b){return rank(b)-rank(a)});
  function rank(d){var a=active(d);return (a===2?1000:a===1.5?500:0)+(d.n>=8||d.recalls>=3?50:0)+d.n}
  order.forEach(function(d){var a=active(d);var want=a>=1.5||(S.labels==="all"&&a>0)||(S.labels==="smart"&&(d.n>=8||d.recalls>=3)&&a>0);
   if(!want||S.labels==="none"&&a<1.5)return;
   var t=d.label.replace(/\.md$/,"");if(t.length>34)t=t.slice(0,33)+"…";var w=c.measureText(t).width+6,x=d.px-w/2,y=d.py-d.pr-14;
   if(a<1.5&&!free(x,y,w,14))return;boxes.push([x,y,w,14]);
   c.globalAlpha=a===0?.3:1;c.lineWidth=4;c.strokeStyle=panelc;c.strokeText(t,x+3,y+7);c.fillStyle=ink;c.fillText(t,x+3,y+7)});
  c.globalAlpha=1}
 var T0=performance.now();
 function hexA(hx,a){hx=(hx||"").trim();if(hx[0]!=="#")return hx;if(hx.length===4)hx="#"+hx[1]+hx[1]+hx[2]+hx[2]+hx[3]+hx[3];
  return "rgba("+parseInt(hx.slice(1,3),16)+","+parseInt(hx.slice(3,5),16)+","+parseInt(hx.slice(5,7),16)+","+a+")"}
 function drawHud(){project();var c=ctx,still=reduce,t=still?0:(performance.now()-T0)/1000;
  c.setTransform(dpr,0,0,dpr,0,0);c.clearRect(0,0,W,H);c.setLineDash([]);
  var acc=css("--accent"),ink=css("--ink"),mute=css("--mute"),col={verified:css("--ok"),unverified:css("--warn"),idea:css("--idea")};
  var cx=W/2,cy=H/2,mr=Math.min(W,H)*.45,focus=S.sel!==null?S.sel:S.hover,TAU=6.2832,i,k;
  var bg=c.createRadialGradient(cx,cy,0,cx,cy,mr*1.35);bg.addColorStop(0,hexA(acc,.12));bg.addColorStop(.55,hexA(acc,.035));bg.addColorStop(1,"rgba(0,0,0,0)");
  c.fillStyle=bg;c.fillRect(0,0,W,H);
  c.strokeStyle=acc;c.lineWidth=1;
  [.25,.5,.75].forEach(function(f){c.globalAlpha=.09;c.beginPath();c.arc(cx,cy,mr*f,0,TAU);c.stroke()});
  c.globalAlpha=.4;c.beginPath();c.arc(cx,cy,mr,0,TAU);c.stroke();
  c.globalAlpha=.15;c.beginPath();c.arc(cx,cy,mr*1.035,0,TAU);c.stroke();
  c.globalAlpha=.07;c.beginPath();c.moveTo(cx-mr,cy);c.lineTo(cx+mr,cy);c.moveTo(cx,cy-mr);c.lineTo(cx,cy+mr);c.stroke();
  c.lineWidth=3;c.globalAlpha=.6;for(k=0;k<6;k++){var s0=t*.15+k*TAU/6;c.beginPath();c.arc(cx,cy,mr*1.075,s0,s0+TAU/14);c.stroke()}
  c.lineWidth=2;c.globalAlpha=.35;for(k=0;k<10;k++){var s1=-t*.25+k*TAU/10;c.beginPath();c.arc(cx,cy,mr*.93,s1,s1+TAU/40);c.stroke()}
  c.lineWidth=1;c.font="9px ui-monospace,Menlo,monospace";c.textAlign="center";c.textBaseline="middle";
  for(i=0;i<72;i++){var an=i*TAU/72+S.ry,big=i%18===0,r0=mr*(big?.955:i%6?.985:.97);c.globalAlpha=big?.8:i%6?.3:.55;
   c.beginPath();c.moveTo(cx+Math.cos(an)*r0,cy+Math.sin(an)*r0);c.lineTo(cx+Math.cos(an)*mr,cy+Math.sin(an)*mr);c.stroke();
   if(big){c.globalAlpha=.55;c.fillStyle=acc;c.fillText(String(i*5),cx+Math.cos(an)*mr*1.13,cy+Math.sin(an)*mr*1.13)}}
  var sa=(t*.8)%TAU;
  if(!still){c.lineWidth=2;for(i=0;i<28;i++){var aa=sa-i*.018;c.globalAlpha=(1-i/28)*.2;c.beginPath();c.moveTo(cx,cy);c.lineTo(cx+Math.cos(aa)*mr,cy+Math.sin(aa)*mr);c.stroke()}}
  c.globalCompositeOperation="lighter";
  var live=[];g.edges.forEach(function(e){if(S[e.type])live.push(e)});
  live.forEach(function(e,ix){var a=byId[e.a],b=byId[e.b],on=focus!==null&&(e.a===focus||e.b===focus);
   var dep=1-Math.max(0,Math.min(1,((a.pz+b.pz)/2+1)/2))*.6;
   c.globalAlpha=focus===null?(.08+.14*dep):(on?.95:.025);c.strokeStyle=e.type==="ref"?acc:mute;c.lineWidth=on?1.8:1;
   c.setLineDash(e.type==="co"?[3,4]:[]);c.beginPath();c.moveTo(a.px,a.py);c.lineTo(b.px,b.py);c.stroke()});
  c.setLineDash([]);
  if(!still){c.fillStyle=acc;live.forEach(function(e,ix){var on=focus!==null&&(e.a===focus||e.b===focus);
    if(focus!==null?!on:(ix%3!==0))return;var a=byId[e.a],b=byId[e.b],p=(t*(on?.6:.3)+ix*.618)%1;
    c.globalAlpha=on?1:.75;c.beginPath();c.arc(a.px+(b.px-a.px)*p,a.py+(b.py-a.py)*p,on?2.6:1.6,0,TAU);c.fill()})}
  P.forEach(function(d){var a=active(d);if(a===0)return;var cl=col[d.status]||mute,r=d.pr*(a===2?1.4:1);
   var ang=Math.atan2(d.py-cy,d.px-cx),df=((sa-ang)%TAU+TAU)%TAU,boost=still?0:(df<.5?1-df/.5:0);
   var hg=c.createRadialGradient(d.px,d.py,0,d.px,d.py,r*3);hg.addColorStop(0,hexA(cl,.35+.4*boost));hg.addColorStop(1,hexA(cl,0));
   c.globalAlpha=adj[d.id].length?1:.5;c.fillStyle=hg;c.beginPath();c.arc(d.px,d.py,r*3,0,TAU);c.fill()});
  c.globalCompositeOperation="source-over";
  P.forEach(function(d){var a=active(d),cl=col[d.status]||mute,r=d.pr*(a===2?1.4:1),dep=1-Math.max(0,Math.min(1,(d.pz+1)/2))*.5;
   c.globalAlpha=a===0?.15:Math.min(1,(adj[d.id].length?1:.55)*(dep+.25));
   c.fillStyle="rgba(3,10,18,.85)";c.beginPath();c.arc(d.px,d.py,r,0,TAU);c.fill();
   c.strokeStyle=cl;c.lineWidth=a===2?2.4:1.6;c.stroke();
   c.fillStyle=a===2?ink:cl;c.beginPath();c.arc(d.px,d.py,Math.max(1.2,r*.42),0,TAU);c.fill()});
  c.globalAlpha=1;c.textAlign="left";c.textBaseline="middle";c.font="11px ui-monospace,Menlo,monospace";
  var boxes=[];function free(x,y,w,hh){for(var j=0;j<boxes.length;j++){var b=boxes[j];if(x<b[0]+b[2]&&x+w>b[0]&&y<b[1]+b[3]&&y+hh>b[1])return false}return true}
  function rank(d){var a=active(d);return (a===2?1000:a===1.5?500:0)+(d.n>=8||d.recalls>=3?50:0)+d.n}
  var order=P.slice().sort(function(a,b){return rank(b)-rank(a)});
  order.forEach(function(d){var a=active(d);if(a===2)return;
   var want=a>=1.5||(S.labels==="all"&&a>0)||(S.labels==="smart"&&(d.n>=8||d.recalls>=3)&&a>0);if(!want)return;
   var tx=d.label.replace(/\.md$/,"");if(tx.length>30)tx=tx.slice(0,29)+"…";var w=c.measureText(tx).width+8,x=d.px+d.pr+8,y=d.py-d.pr-12;
   if(a<1.5&&!free(x,y-6,w,14))return;boxes.push([x,y-6,w,14]);
   c.globalAlpha=.6;c.strokeStyle=acc;c.lineWidth=1;c.beginPath();c.moveTo(d.px+d.pr*.7,d.py-d.pr*.7);c.lineTo(x,y);c.lineTo(x+w,y);c.stroke();
   c.globalAlpha=1;c.lineWidth=3;c.strokeStyle="rgba(3,7,12,.9)";c.strokeText(tx,x+2,y-6);c.fillStyle=a>=1.5?ink:hexA(ink,.85);c.fillText(tx,x+2,y-6)});
  if(focus!==null){var d=byId[focus],rr=d.pr*1.4+10,cl=col[d.status]||mute;
   c.strokeStyle=acc;c.globalAlpha=.95;c.lineWidth=1.5;c.setLineDash([6,5]);c.lineDashOffset=-t*20;c.beginPath();c.arc(d.px,d.py,rr,0,TAU);c.stroke();c.setLineDash([]);c.lineDashOffset=0;
   var q=rr+7,L=7;c.lineWidth=2;[[-1,-1],[1,-1],[-1,1],[1,1]].forEach(function(s){c.beginPath();c.moveTo(d.px+s[0]*q,d.py+s[1]*(q-L));c.lineTo(d.px+s[0]*q,d.py+s[1]*q);c.lineTo(d.px+s[0]*(q-L),d.py+s[1]*q);c.stroke()});
   var side=d.px<cx?-1:1,ex=d.px+side*(rr+40),ey=Math.max(46,Math.min(H-46,d.py-rr-20)),bw=200,bx=side>0?ex:ex-bw;bx=Math.max(6,Math.min(W-bw-6,bx));
   c.lineWidth=1;c.beginPath();c.moveTo(d.px+side*rr*.7,d.py-rr*.7);c.lineTo(ex,ey);c.lineTo(side>0?bx+bw:bx,ey);c.stroke();
   c.fillStyle="rgba(3,12,22,.88)";c.fillRect(bx,ey+4,bw,50);c.strokeRect(bx,ey+4,bw,50);
   var nm=d.label.replace(/\.md$/,"");if(nm.length>26)nm=nm.slice(0,25)+"…";
   c.font="bold 12px ui-monospace,Menlo,monospace";c.fillStyle=ink;c.fillText(nm.toUpperCase(),bx+8,ey+17);
   c.font="10px ui-monospace,Menlo,monospace";c.fillStyle=cl;c.fillText(d.status.toUpperCase(),bx+8,ey+32);
   c.fillStyle=acc;c.fillText(d.n+" NOTES · "+adj[d.id].length+" LINKS · "+d.recalls+" RECALLS",bx+8,ey+45)}
  c.globalAlpha=.85;c.fillStyle=acc;c.font="10px ui-monospace,Menlo,monospace";
  var deg=function(v){return Math.round(((v*57.2958)%360+360)%360)};
  c.textAlign="left";c.fillText("NEURAL MAP // LIVING BRAIN",12,16);c.fillText(nodes.length+" FILES · "+g.edges.length+" LINKS",12,30);
  c.textAlign="right";c.fillText("ROT "+deg(S.ry)+"°  TILT "+Math.round(S.rx*57.3)+"°",W-12,16);c.fillText("ZOOM "+S.zoom.toFixed(2)+"x",W-12,30);
  c.textAlign="left";var blink=still||Math.floor(t*2)%2===0;c.globalAlpha=blink?1:.3;c.beginPath();c.arc(16,H-16,3.5,0,TAU);c.fill();
  c.globalAlpha=.85;c.fillText(still?"SCAN PAUSED (REDUCED MOTION)":"SCAN ACTIVE",26,H-16);
  c.textAlign="right";c.fillText(focus!==null?"TARGET LOCK: "+byId[focus].label.replace(/\.md$/,"").slice(0,28).toUpperCase():"STANDBY",W-12,H-16);
  c.textAlign="left";c.globalAlpha=1}
 var raf=0;function kick(){S.dirty=true;if(!raf)raf=requestAnimationFrame(frame)}
 function frame(){raf=0;if(!cv.isConnected)return;
  if(!S.drag){S.ry+=S.vy;S.rx+=S.vx;S.vy*=.93;S.vx*=.93;if(Math.abs(S.vy)<1e-4)S.vy=0;if(Math.abs(S.vx)<1e-4)S.vx=0;
   if(S.auto&&S.hover===null&&S.sel===null)S.ry+=.003}
  S.rx=Math.max(-1.45,Math.min(1.45,S.rx));
  draw();S.dirty=false;
  if(S.auto||S.drag||S.vy||S.vx||(isHud()&&!reduce))raf=requestAnimationFrame(frame)}
 function pick(ev){var r=cv.getBoundingClientRect(),x=ev.clientX-r.left,y=ev.clientY-r.top,best=null;
  for(var i=P.length-1;i>=0;i--){var d=P[i],dx=d.px-x,dy=d.py-y;if(dx*dx+dy*dy<=Math.pow(Math.max(d.pr+5,11),2)){best=d;break}}return best}
 var down=null;
 cv.addEventListener("pointerdown",function(e){cv.setPointerCapture(e.pointerId);down={x:e.clientX,y:e.clientY,moved:false};S.drag=true;S.vx=S.vy=0;kick()});
 cv.addEventListener("pointermove",function(e){
  if(down&&S.drag){var dx=e.clientX-down.x,dy=e.clientY-down.y;if(Math.abs(dx)+Math.abs(dy)>3)down.moved=true;
   if(down.moved){S.ry+=(e.clientX-(down.lx||down.x))*.008;S.rx+=(e.clientY-(down.ly||down.y))*.008;S.vy=(e.clientX-(down.lx||down.x))*.0015;S.vx=(e.clientY-(down.ly||down.y))*.0015}
   down.lx=e.clientX;down.ly=e.clientY;kick();return}
  var p=pick(e),id=p?p.id:null;cv.style.cursor=p?"pointer":"grab";if(id!==S.hover){S.hover=id;if(id!==null&&typeof sfx!=="undefined")sfx.blip();kick()}});
 cv.addEventListener("pointerup",function(e){var was=down;down=null;S.drag=false;
  if(was&&!was.moved){var p=pick(e);select(p?p.id:null)}kick()});
 cv.addEventListener("pointerleave",function(){if(!down&&S.hover!==null){S.hover=null;kick()}});
 cv.addEventListener("wheel",function(e){e.preventDefault();S.zoom=Math.max(.4,Math.min(4,S.zoom*(e.deltaY<0?1.1:.91)));kick()},{passive:false});
 cv.addEventListener("keydown",function(e){var k=e.key,u=true;
  if(k==="ArrowLeft")S.ry-=.12;else if(k==="ArrowRight")S.ry+=.12;else if(k==="ArrowUp")S.rx-=.12;else if(k==="ArrowDown")S.rx+=.12;
  else if(k==="+"||k==="=")S.zoom=Math.min(4,S.zoom*1.15);else if(k==="-")S.zoom=Math.max(.4,S.zoom/1.15);else u=false;
  if(u){e.preventDefault();kick()}});
 window.addEventListener("resize",size);
 try{window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change",kick)}catch(e){}

 function select(id){if(typeof sfx!=="undefined"){if(id!==null)sfx.chime();else if(S.sel!==null)sfx.back()}S.sel=id;S.auto=S.auto&&id===null;autoBtn.textContent=S.auto?"Pause rotation":"Rotate";describe();kick()}
 function describe(){clear(panel);
  if(S.sel===null){panel.appendChild(h("div",{class:"sub"},["Click a circle to see which files it connects to. Hover to preview."]));
   var top=nodes.slice().sort(function(a,b){return adj[b.id].length-adj[a.id].length}).slice(0,8).filter(function(d){return adj[d.id].length});
   if(top.length){panel.appendChild(h("h2",{style:"margin-top:12px"},["Most connected"]));
    top.forEach(function(d){panel.appendChild(h("div",{},[h("button",{class:"sm",style:"margin:2px 0;text-align:left",onclick:function(){select(d.id)}},[d.label.replace(/\.md$/,"")+" ("+adj[d.id].length+")"])]))})}return}
  var d=byId[S.sel];
  panel.appendChild(h("div",{style:"font-weight:650;overflow-wrap:anywhere"},[d.source]));
  panel.appendChild(h("div",{class:"m sub",style:"margin:4px 0"},[sChip(d.status)," "+d.n+" notes, returned by recall "+d.recalls+" time"+(d.recalls===1?"":"s")]));
  panel.appendChild(h("button",{class:"sm",onclick:function(){go("notes",{source:d.source})}},["Open its notes"]));
  panel.appendChild(h("button",{class:"sm",style:"margin-left:6px",onclick:function(){select(null)}},["Clear"]));
  var refs=adj[d.id].filter(function(x){return x.type==="ref"}),cos=adj[d.id].filter(function(x){return x.type==="co"}).sort(function(a,b){return b.w-a.w});
  function list(title,arr,extra){panel.appendChild(h("h2",{style:"margin-top:12px"},[title+" ("+arr.length+")"]));
   if(!arr.length)panel.appendChild(h("div",{class:"sub"},["None."]));
   arr.forEach(function(x){var o=byId[x.id];panel.appendChild(h("div",{},[h("button",{class:"sm",style:"margin:2px 0;text-align:left",onclick:function(){select(o.id)}},[o.label.replace(/\.md$/,"")+(extra?" ("+x.w+"x)":"")])]))})}
  list("Mentions or is mentioned by",refs,false);list("Looked up together with",cos,true)}
 describe();size();if(window.ResizeObserver){var ro=new ResizeObserver(size);ro.observe(cv)}kick()})}

function barChart(data,key,label,cls,W,H){var mx=Math.max.apply(null,[1].concat(data.map(function(d){return d[key]})));
 var pl=34,pb=34,pt=8,bw=(W-pl-6)/data.length,svg=sv("svg",{viewBox:"0 0 "+W+" "+H,role:"img","aria-label":label});
 svg.appendChild(sv("line",{class:"ax",x1:pl,y1:H-pb,x2:W-4,y2:H-pb}));
 svg.appendChild(sv("text",{x:pl-6,y:pt+8,"text-anchor":"end"},[String(mx)]));svg.appendChild(sv("text",{x:pl-6,y:H-pb,"text-anchor":"end"},["0"]));
 var step=Math.ceil(data.length/10);
 data.forEach(function(d,i){var bh=(H-pb-pt)*d[key]/mx,x=pl+i*bw;
  svg.appendChild(sv("rect",{class:cls,x:x+1,y:H-pb-bh,width:Math.max(1,bw-2),height:bh,rx:2},[sv("title",{},[d.lab+": "+d[key]])]));
  if(i%step===0)svg.appendChild(sv("text",{x:x+bw/2,y:H-pb+14,"text-anchor":"middle"},[d.lab]))});
 return svg}

function stackChart(rows,keys,classes,names,W){var rh=24,H=rows.length*rh+28,pl=150,mx=Math.max.apply(null,[1].concat(rows.map(function(r){return keys.reduce(function(a,k){return a+(r[k]||0)},0)})));
 var svg=sv("svg",{viewBox:"0 0 "+W+" "+H,role:"img"});
 rows.forEach(function(r,i){var y=i*rh+4,x=pl;svg.appendChild(sv("text",{x:pl-8,y:y+13,"text-anchor":"end"},[r.folder.length>22?r.folder.slice(0,21)+"…":r.folder]));
  keys.forEach(function(k,j){var w=(W-pl-40)*(r[k]||0)/mx;if(w<=0)return;
   svg.appendChild(sv("rect",{class:classes[j],x:x,y:y,width:w,height:rh-8,rx:2},[sv("title",{},[r.folder+": "+names[j]+" "+r[k]])]));x+=w});
  svg.appendChild(sv("text",{x:x+6,y:y+13},[String(keys.reduce(function(a,k){return a+(r[k]||0)},0))]))});
 return svg}

function charts(m){return api("/api/charts").then(function(c){clear(m);
 function card(title,note,svg){return h("div",{class:"card chart",style:"margin-bottom:14px"},[h("h2",{style:"margin-top:0"},[title]),h("div",{class:"sub",style:"margin-bottom:6px"},[note]),svg])}
 var add=c.added.map(function(d){return {lab:d.month,n:d.n}});
 m.appendChild(card("When notes are dated","Count of notes by their as-of month. The last bar, if present, is notes with no date.",barChart(add,"n","Notes by month","b1",900,240)));
 var rc=c.recalls_by_day.map(function(d){return {lab:d.day.slice(5),n:d.n}});
 var tot=rc.reduce(function(a,d){return a+d.n},0);
 m.appendChild(card("Lookups per day (last 30 days)",tot+" lookups in 30 days.",barChart(rc,"n","Lookups per day","b1",900,220)));
 var lg=h("div",{class:"legend",style:"margin:6px 0"},[sChip("verified"),sChip("unverified"),sChip("idea")]);
 var c1=card("Status by folder","How much of each folder is verified, unverified or an idea.",stackChart(c.folders,["verified","unverified","idea"],["verified","unverified","idea"],["verified","unverified","idea"],900));
 c1.insertBefore(lg,c1.lastChild);m.appendChild(c1);
 var lg2=h("div",{class:"legend",style:"margin:6px 0"},[h("span",{},["green: 14 days or newer"]),h("span",{},["blue: up to 60 days"]),h("span",{},["orange: older than 60 days"]),h("span",{},["gray: undated"])]);
 var c2=card("Freshness by folder","Age of each folder's notes, from their as-of dates.",stackChart(c.folders,["fresh","d60","older","undated"],["a1","a2","a3","a4"],["14 days or newer","up to 60 days","older than 60 days","undated"],900));
 c2.insertBefore(lg2,c2.lastChild);m.appendChild(c2)})}

var THEME="classic";try{THEME=localStorage.getItem("brainTheme")==="hud"?"hud":"classic"}catch(e){}
function isHud(){return THEME==="hud"}
function applyTheme(){var b=$("#themeBtn");
 if(isHud())document.documentElement.setAttribute("data-theme","hud");else document.documentElement.removeAttribute("data-theme");
 b.textContent=isHud()?"Classic look":"HUD mode";b.setAttribute("aria-pressed",String(isHud()))}
$("#themeBtn").addEventListener("click",function(){THEME=isHud()?"classic":"hud";try{localStorage.setItem("brainTheme",THEME)}catch(e){}applyTheme();if(isHud())setTimeout(function(){sfx.power()},0);render()});
applyTheme();
var SOUND=true;try{SOUND=localStorage.getItem("brainSound")!=="off"}catch(e){}
var AC=null,lastBlip=0;
function audio(){if(!SOUND||!isHud())return null;try{if(!AC){var A=window.AudioContext||window.webkitAudioContext;if(!A)return null;AC=new A()}if(AC.state==="suspended")AC.resume();return AC}catch(e){return null}}
function tone(f1,f2,dur,vol,type,delay){var a=audio();if(!a)return;var t=a.currentTime+(delay||0),o=a.createOscillator(),g=a.createGain();
 o.type=type||"sine";o.frequency.setValueAtTime(f1,t);if(f2)o.frequency.exponentialRampToValueAtTime(f2,t+dur*.6);
 g.gain.setValueAtTime(0,t);g.gain.linearRampToValueAtTime(vol,t+.008);g.gain.exponentialRampToValueAtTime(.0001,t+dur);
 o.connect(g);g.connect(a.destination);o.start(t);o.stop(t+dur+.02)}
var sfx={
 blip:function(){var n=Date.now();if(n-lastBlip<90)return;lastBlip=n;tone(1900,2500,.07,.025,"sine")},
 chime:function(){tone(880,0,.45,.05,"triangle");tone(1320,0,.5,.04,"triangle",.06);tone(2640,0,.35,.015,"sine",.12)},
 back:function(){tone(1320,660,.22,.035,"triangle")},
 tick:function(){tone(1250,0,.05,.02,"sine")},
 synapse:function(){tone(660,0,.18,.022,"sine");tone(990,0,.18,.02,"sine",.05);tone(1485,0,.25,.018,"sine",.1);tone(1980,0,.3,.012,"triangle",.16)},
 power:function(){tone(220,880,.35,.04,"sine");tone(660,1760,.4,.02,"triangle",.1)}};
function soundBtn(){var b=$("#soundBtn");b.textContent=SOUND?"Sound on":"Sound off";b.setAttribute("aria-pressed",String(SOUND))}
$("#soundBtn").addEventListener("click",function(){SOUND=!SOUND;try{localStorage.setItem("brainSound",SOUND?"on":"off")}catch(e){}soundBtn();if(SOUND)sfx.chime()});
soundBtn();
document.addEventListener("click",function(e){if(!isHud())return;var el=e.target.closest&&e.target.closest(".row,button.card,nav button,button.sm,.bars .r");if(el&&el.id!=="soundBtn")sfx.tick()},true);

function rng(seed){return function(){seed|=0;seed=seed+0x6D2B79F5|0;var t=Math.imul(seed^seed>>>15,1|seed);t=t+Math.imul(t^t>>>7,61|t)^t;return((t^t>>>14)>>>0)/4294967296}}
var BRAIN=null;
function brainShapes(){if(BRAIN)return BRAIN;
 var B=new Path2D();B.moveTo(100,220);B.bezierCurveTo(55,190,48,120,95,80);B.bezierCurveTo(130,45,190,30,250,28);
 B.bezierCurveTo(320,24,390,40,430,80);B.bezierCurveTo(470,115,478,175,452,212);B.bezierCurveTo(435,236,405,240,380,236);
 B.bezierCurveTo(350,250,320,262,280,266);B.bezierCurveTo(230,272,180,266,150,252);B.bezierCurveTo(125,242,110,232,100,220);B.closePath();
 var C=new Path2D();C.ellipse(392,264,58,30,-0.15,0,6.2832);
 var S=new Path2D();S.moveTo(318,258);S.bezierCurveTo(325,290,330,315,334,345);S.lineTo(362,345);S.bezierCurveTo(358,312,352,285,350,262);S.closePath();
 var F=new Path2D();
 F.moveTo(150,206);F.bezierCurveTo(200,196,260,192,300,178);F.bezierCurveTo(325,168,338,156,348,142);
 F.moveTo(258,32);F.bezierCurveTo(250,70,262,100,246,130);F.bezierCurveTo(236,150,240,165,232,180);
 F.moveTo(120,95);F.bezierCurveTo(150,110,140,140,175,150);F.moveTo(95,150);F.bezierCurveTo(125,160,130,185,160,190);
 F.moveTo(185,48);F.bezierCurveTo(195,80,175,100,200,125);F.bezierCurveTo(212,140,200,160,215,175);
 F.moveTo(300,35);F.bezierCurveTo(296,70,320,90,305,120);F.moveTo(350,48);F.bezierCurveTo(345,80,372,100,360,135);
 F.moveTo(400,70);F.bezierCurveTo(395,110,425,130,415,170);F.moveTo(440,140);F.bezierCurveTo(420,165,435,185,420,205);
 F.moveTo(190,228);F.bezierCurveTo(230,222,260,232,300,222);F.moveTo(220,250);F.bezierCurveTo(255,244,290,252,330,240);
 F.moveTo(355,250);F.bezierCurveTo(375,256,400,250,430,256);F.moveTo(350,268);F.bezierCurveTo(380,274,410,268,440,272);F.moveTo(360,284);F.bezierCurveTo(385,290,410,284,432,286);
 var hc=document.createElement("canvas").getContext("2d");
 function region(x,y){if(hc.isPointInPath(C,x,y))return 4;if(!hc.isPointInPath(B,x,y))return -1;
  if(y>188&&x>130&&x<372)return 3;if(x<218)return 0;if(x>378)return 2;return 1}
 var r=rng(7),N=[];while(N.length<170){var x=50+r()*430,y=22+r()*300,g=region(x,y);if(g>=0)N.push({x:x,y:y,g:g,u:r()})}
 var T=[],seen={};N.forEach(function(a,i){var d=N.map(function(b,j){return [j,(a.x-b.x)*(a.x-b.x)+(a.y-b.y)*(a.y-b.y)]}).sort(function(p,q){return p[1]-q[1]});
  for(var k=1;k<=3;k++){var j=d[k][0],key=Math.min(i,j)+"-"+Math.max(i,j);if(seen[key])continue;seen[key]=1;var b=N[j],dx=b.x-a.x,dy=b.y-a.y,cx,cy;
   if(Math.abs(dx)>Math.abs(dy)){cx=b.x-Math.sign(dx)*Math.abs(dy);cy=a.y}else{cx=a.x;cy=b.y-Math.sign(dy)*Math.abs(dx)}
   var l1=Math.hypot(cx-a.x,cy-a.y),l2=Math.hypot(b.x-cx,b.y-cy);T.push({a:i,b:j,cx:cx,cy:cy,l1:l1,len:l1+l2})}});
 var adjT=N.map(function(){return []});T.forEach(function(t,ix){adjT[t.a].push(ix);adjT[t.b].push(ix)});
 BRAIN={B:B,C:C,S:S,F:F,N:N,T:T,adjT:adjT,region:region,names:["FRONTAL","PARIETAL","OCCIPITAL","TEMPORAL","CEREBELLUM"]};return BRAIN}

function brainCard(s,ch){var Z=brainShapes(),reduce=window.matchMedia&&window.matchMedia("(prefers-reduced-motion: reduce)").matches;
 var folders=(ch.folders||[]).slice(0,5),st=s.by_status,tot=Math.max(1,(st.verified||0)+(st.unverified||0)+(st.idea||0));
 var rec7=(ch.recalls_by_day||[]).slice(-7).reduce(function(a,d){return a+d.n},0),rate=Math.min(9,1.4+rec7*.35);
 Z.N.forEach(function(n){n.st=n.u<(st.verified||0)/tot?"verified":n.u<((st.verified||0)+(st.unverified||0))/tot?"unverified":"idea"});
 var cv=h("canvas",{class:"brainc",tabindex:"0",role:"img","aria-label":"Animated brain. Each region stands for one of your biggest folders; hover to see which, click to fire it."});
 var info=h("div",{class:"sub",style:"margin-top:8px;min-height:22px"},["Hover a region of the brain to see which folder it holds. Click it to fire it up."]);
 var card=h("div",{class:"card"},[h("div",{class:"lbl",style:"margin-bottom:6px"},["Cognitive core"]),cv,info]);
 var ctx=cv.getContext("2d"),W=0,H=0,dpr=1,sc=1,ox=0,oy=0,pulses=[],flashes=[],hover=-1,lockR=-1,last=performance.now(),acc=0,T0=last,raf=0;
 function css(n){return getComputedStyle(document.documentElement).getPropertyValue(n).trim()}
 function size(){var r=cv.getBoundingClientRect();dpr=window.devicePixelRatio||1;W=Math.max(200,r.width);H=Math.max(180,r.height);cv.width=W*dpr;cv.height=H*dpr;
  sc=Math.min(W/540,(H-40)/360);ox=(W-500*sc)/2;oy=(H-30-350*sc)/2+4;if(reduce)draw(0)}
 function spawn(from,depth,g){var list=Z.adjT[from];if(!list.length)return;var ix=list[Math.floor(Math.random()*list.length)],t=Z.T[ix];
  pulses.push({t:ix,rev:t.b===from,p:0,sp:(90+Math.random()*90)/t.len,depth:depth||0,g:g})}
 function randomNeuron(g){var c=Z.N.map(function(n,i){return i}).filter(function(i){return g===undefined||g<0||Z.N[i].g===g});return c[Math.floor(Math.random()*c.length)]}
 function burst(g){for(var i=0;i<14;i++)spawn(randomNeuron(g),0,g);if(typeof sfx!=="undefined")sfx.synapse()}
 function pos(pu){var t=Z.T[pu.t],a=Z.N[t.a],b=Z.N[t.b],d=(pu.rev?1-pu.p:pu.p)*t.len;
  if(d<=t.l1){var f=t.l1?d/t.l1:0;return [a.x+(t.cx-a.x)*f,a.y+(t.cy-a.y)*f]}var f2=(d-t.l1)/Math.max(1e-6,t.len-t.l1);return [t.cx+(b.x-t.cx)*f2,t.cy+(b.y-t.cy)*f2]}
 function hexA(hx,a){hx=(hx||"").trim();if(hx[0]!=="#")return hx;if(hx.length===4)hx="#"+hx[1]+hx[1]+hx[2]+hx[2]+hx[3]+hx[3];
  return "rgba("+parseInt(hx.slice(1,3),16)+","+parseInt(hx.slice(3,5),16)+","+parseInt(hx.slice(5,7),16)+","+a+")"}
 function draw(t){var c=ctx,A=css("--accent"),ink=css("--ink"),col={verified:css("--ok"),unverified:css("--warn"),idea:css("--idea")},sel=lockR>=0?lockR:hover;
  c.setTransform(dpr,0,0,dpr,0,0);c.clearRect(0,0,W,H);
  var bg=c.createRadialGradient(W/2,H*.45,0,W/2,H*.45,Math.max(W,H)*.6);bg.addColorStop(0,hexA(A,.13));bg.addColorStop(1,"rgba(0,0,0,0)");c.fillStyle=bg;c.fillRect(0,0,W,H);
  c.setTransform(dpr*sc,0,0,dpr*sc,dpr*ox,dpr*oy);
  var fg=c.createLinearGradient(0,20,0,340);fg.addColorStop(0,hexA(A,.10));fg.addColorStop(1,hexA(A,.03));c.fillStyle=fg;
  [Z.B,Z.C,Z.S].forEach(function(p){c.fill(p)});
  c.save();c.clip(Z.B);c.lineWidth=1.2/sc*1.2;c.strokeStyle=A;c.globalAlpha=.32;c.stroke(Z.F);c.restore();
  c.save();c.clip(Z.C);c.globalAlpha=.32;c.strokeStyle=A;c.lineWidth=1;c.stroke(Z.F);c.restore();
  c.strokeStyle=A;c.lineWidth=2;c.globalAlpha=.9;c.shadowColor=A;c.shadowBlur=14;[Z.B,Z.C,Z.S].forEach(function(p){c.stroke(p)});c.shadowBlur=0;
  c.globalAlpha=.18;c.save();c.translate(4,3);[Z.B,Z.C].forEach(function(p){c.stroke(p)});c.restore();
  c.globalCompositeOperation="lighter";c.lineWidth=1;
  Z.T.forEach(function(tr){var a=Z.N[tr.a],b=Z.N[tr.b],on=sel>=0&&(a.g===sel||b.g===sel);c.globalAlpha=sel<0?.13:(on?.35:.05);c.strokeStyle=A;
   c.beginPath();c.moveTo(a.x,a.y);c.lineTo(tr.cx,tr.cy);c.lineTo(b.x,b.y);c.stroke()});
  pulses.forEach(function(pu){var p=pos(pu),q;var back={p:Math.max(0,pu.p-.18/Math.max(.3,pu.sp)),t:pu.t,rev:pu.rev};q=pos(back);
   var gr=c.createLinearGradient(q[0],q[1],p[0],p[1]);gr.addColorStop(0,hexA(A,0));gr.addColorStop(1,hexA(A,.95));c.strokeStyle=gr;c.globalAlpha=1;c.lineWidth=2;
   c.beginPath();c.moveTo(q[0],q[1]);c.lineTo(p[0],p[1]);c.stroke();c.fillStyle=ink;c.beginPath();c.arc(p[0],p[1],2.2,0,6.2832);c.fill()});
  flashes.forEach(function(f){var k=(t-f.t0)/600;if(k>1)return;var n=Z.N[f.n],cl=col[n.st];c.globalAlpha=(1-k)*.9;
   var hg=c.createRadialGradient(n.x,n.y,0,n.x,n.y,6+k*22);hg.addColorStop(0,hexA(cl,.9));hg.addColorStop(1,hexA(cl,0));c.fillStyle=hg;c.beginPath();c.arc(n.x,n.y,6+k*22,0,6.2832);c.fill();
   c.strokeStyle=cl;c.lineWidth=1;c.beginPath();c.arc(n.x,n.y,4+k*16,0,6.2832);c.stroke()});
  c.globalCompositeOperation="source-over";
  Z.N.forEach(function(n){var on=sel<0||n.g===sel;c.globalAlpha=on?.95:.25;c.fillStyle=col[n.st];c.beginPath();c.arc(n.x,n.y,on&&sel>=0?2.6:1.9,0,6.2832);c.fill()});
  if(!reduce){var sy=20+((t-T0)/22)%340;c.save();c.clip(Z.B);var sg=c.createLinearGradient(0,sy-18,0,sy);sg.addColorStop(0,hexA(A,0));sg.addColorStop(1,hexA(A,.35));
   c.globalAlpha=1;c.fillStyle=sg;c.fillRect(40,sy-18,450,18);c.fillStyle=A;c.globalAlpha=.6;c.fillRect(40,sy,450,1);c.restore()}
  c.setTransform(dpr,0,0,dpr,0,0);c.globalAlpha=.85;c.fillStyle=A;c.font="10px ui-monospace,Menlo,monospace";c.textBaseline="middle";
  c.textAlign="left";c.fillText("COGNITIVE CORE // "+(reduce?"STANDBY":"ACTIVE"),10,14);c.fillText(s.total+" MEMORIES · "+s.files+" FILES",10,28);
  c.textAlign="right";c.fillText("SYNAPSE RATE "+rate.toFixed(1)+"/S",W-10,14);c.fillText(rec7+" LOOKUPS · 7 DAYS",W-10,28);
  if(sel>=0){var nm=Z.names[sel],fo=folders[sel],ax=(sel===0?120:sel===1?290:sel===2?430:sel===3?250:392)*sc+ox,ay=(sel===4?262:sel===3?220:sel===2?150:90)*sc+oy;
   var lab=fo?fo.folder:"(no folder)",lines=[nm+" LOBE",lab.length>26?lab.slice(0,25)+"…":lab,fo?fo.total+" NOTES · "+fo.verified+" VERIFIED":""];
   c.font="bold 11px ui-monospace,Menlo,monospace";var bw=Math.max.apply(null,lines.map(function(x){return c.measureText(x).width}))+16,bx=Math.min(W-bw-6,Math.max(6,ax+30)),by=Math.max(36,ay-60);
   c.globalAlpha=1;c.strokeStyle=A;c.lineWidth=1;c.beginPath();c.moveTo(ax,ay);c.lineTo(bx,by+22);c.stroke();c.fillStyle="rgba(3,12,22,.9)";c.fillRect(bx,by,bw,46);c.strokeRect(bx,by,bw,46);
   c.textAlign="left";c.fillStyle=A;c.fillText(lines[0],bx+8,by+11);c.font="11px ui-monospace,Menlo,monospace";c.fillStyle=ink;c.fillText(lines[1],bx+8,by+25);c.fillStyle=css("--mute");c.fillText(lines[2],bx+8,by+38)}
  var days=ch.recalls_by_day||[],mx=Math.max.apply(null,[1].concat(days.map(function(d){return d.n}))),y0=H-8,wv=W-20;
  c.globalAlpha=.25;c.strokeStyle=A;c.beginPath();c.moveTo(10,y0);c.lineTo(W-10,y0);c.stroke();
  c.globalAlpha=.9;c.lineWidth=1.5;c.shadowColor=A;c.shadowBlur=8;c.beginPath();days.forEach(function(d,i){var x=10+i*wv/Math.max(1,days.length-1),y=y0-14*d.n/mx;if(i)c.lineTo(x,y);else c.moveTo(x,y)});c.stroke();c.shadowBlur=0;
  c.globalAlpha=1;c.textAlign="left"}
 function frame(now){raf=0;if(!cv.isConnected||!isHud())return;var dt=Math.min(.05,(now-last)/1000);last=now;
  acc+=dt*rate;while(acc>=1){acc-=1;spawn(randomNeuron(),0)}
  pulses=pulses.filter(function(pu){pu.p+=pu.sp*dt;if(pu.p<1)return true;var t=Z.T[pu.t],end=pu.rev?t.a:t.b;flashes.push({n:end,t0:now});
   if(pu.depth<3&&Math.random()<(pu.g!==undefined?.7:.35))spawn(end,pu.depth+1,pu.g);return false});
  if(pulses.length>160)pulses.splice(0,pulses.length-160);flashes=flashes.filter(function(f){return now-f.t0<600});
  draw(now);raf=requestAnimationFrame(frame)}
 function toBrain(e){var r=cv.getBoundingClientRect();return [((e.clientX-r.left)-ox)/sc,((e.clientY-r.top)-oy)/sc]}
 cv.addEventListener("pointermove",function(e){var p=toBrain(e),g=Z.region(p[0],p[1]);if(g!==hover){hover=g;cv.style.cursor=g>=0?"pointer":"default";if(g>=0&&typeof sfx!=="undefined")sfx.blip();var show=g>=0?g:lockR;describe(show,show>=0&&show===lockR);if(reduce)draw(0)}});
 cv.addEventListener("pointerleave",function(){hover=-1;describe(lockR,lockR>=0);if(reduce)draw(0)});
 cv.addEventListener("click",function(e){var p=toBrain(e),g=Z.region(p[0],p[1]);if(g<0){lockR=-1;describe(-1);if(reduce)draw(0);return}
  lockR=g;if(typeof sfx!=="undefined")sfx.chime();burst(g);describe(g,true);if(reduce)draw(0)});
 cv.addEventListener("keydown",function(e){if(e.key==="Enter"||e.key===" "){e.preventDefault();lockR=(lockR+1)%5;burst(lockR);if(typeof sfx!=="undefined")sfx.chime();describe(lockR,true)}});
 function describe(g,locked){clear(info);if(g<0){info.appendChild(document.createTextNode("Hover a region of the brain to see which folder it holds. Click it to fire it up."));return}
  var fo=folders[g];info.appendChild(document.createTextNode(Z.names[g].charAt(0)+Z.names[g].slice(1).toLowerCase()+" region: "+(fo?fo.folder+", "+fo.total+" notes. ":"no folder assigned. ")));
  if(fo&&locked)info.appendChild(h("button",{class:"sm",onclick:function(){go("notes",{folder:fo.folder})}},["Open these notes"]))}
 setTimeout(function(){size();if(window.ResizeObserver)new ResizeObserver(size).observe(cv);if(reduce){Z.N.slice(0,12).forEach(function(n,i){flashes.push({n:i*13%Z.N.length,t0:0})});draw(0)}else raf=requestAnimationFrame(frame)},0);
 return card}

function reactor(s){var st=s.by_status,tot=Math.max(1,s.total),C=130,svg=sv("svg",{viewBox:"0 0 260 260",role:"img","aria-label":"Ring: notes by status, and how many have been recalled"});
 svg.appendChild(sv("circle",{cx:C,cy:C,r:126,fill:"none",stroke:"var(--line)","stroke-width":1}));
 var t1=sv("g",{class:"ticks"});for(var i=0;i<72;i++){var a=i*Math.PI/36,r1=i%6?116:111;t1.appendChild(sv("line",{x1:C+Math.cos(a)*r1,y1:C+Math.sin(a)*r1,x2:C+Math.cos(a)*121,y2:C+Math.sin(a)*121,stroke:"var(--accent)","stroke-opacity":i%6?.35:.8,"stroke-width":i%6?1:2}))}svg.appendChild(t1);
 var R=98,L=2*Math.PI*R,off=0;
 svg.appendChild(sv("circle",{cx:C,cy:C,r:R,fill:"none",stroke:"var(--chip)","stroke-width":16}));
 ["verified","unverified","idea"].forEach(function(k){var v=(st[k]||0)/tot*L;if(v<=0)return;
  svg.appendChild(sv("circle",{cx:C,cy:C,r:R,fill:"none",stroke:k==="verified"?"var(--ok)":k==="unverified"?"var(--warn)":"var(--idea)","stroke-width":16,
   "stroke-dasharray":Math.max(0,v-3)+" "+(L-Math.max(0,v-3)),"stroke-dashoffset":-off,transform:"rotate(-90 "+C+" "+C+")",style:"filter:drop-shadow(0 0 5px "+(k==="verified"?"var(--ok)":k==="unverified"?"var(--warn)":"var(--idea)")+")"},[sv("title",{},[k+": "+(st[k]||0)])]));off+=v});
 var R2=76,L2=2*Math.PI*R2,rec=Math.max(0,s.total-s.retired-s.never_recalled),fr=rec/Math.max(1,s.total-s.retired);
 svg.appendChild(sv("circle",{cx:C,cy:C,r:R2,fill:"none",stroke:"var(--chip)","stroke-width":6}));
 svg.appendChild(sv("circle",{cx:C,cy:C,r:R2,fill:"none",stroke:"var(--accent)","stroke-width":6,"stroke-linecap":"round","stroke-dasharray":(fr*L2)+" "+L2,transform:"rotate(-90 "+C+" "+C+")",style:"filter:drop-shadow(0 0 6px var(--accent))"},[sv("title",{},[rec+" notes have been recalled at least once"])]));
 var t2=sv("g",{class:"ticks2"});for(var j=0;j<4;j++){var b=j*Math.PI/2;t2.appendChild(sv("path",{d:"M"+(C+Math.cos(b-.25)*62)+" "+(C+Math.sin(b-.25)*62)+" A62 62 0 0 1 "+(C+Math.cos(b+.25)*62)+" "+(C+Math.sin(b+.25)*62),fill:"none",stroke:"var(--accent)","stroke-opacity":.7,"stroke-width":2}))}svg.appendChild(t2);
 svg.appendChild(sv("text",{class:"big",x:C,y:C+6,"text-anchor":"middle"},[String(s.total)]));
 svg.appendChild(sv("text",{x:C,y:C+28,"text-anchor":"middle","font-size":11,"letter-spacing":"3"},["NOTES"]));
 svg.appendChild(sv("text",{x:C,y:C-30,"text-anchor":"middle","font-size":10,"letter-spacing":"1"},[Math.round(fr*100)+"% RECALLED"]));
 function line(lbl,val,chipk){return h("div",{},[chipk?sChip(lbl):h("span",{},[lbl]),h("span",{},[String(val)])])}
 return h("div",{class:"card"},[h("div",{class:"lbl",style:"margin-bottom:8px"},["Core status"]),h("div",{class:"reactor"},[svg,h("div",{class:"rl"},[
  line("verified",st.verified||0,true),line("unverified",st.unverified||0,true),line("idea",st.idea||0,true),
  line("recalled at least once",rec),line("lookups so far",s.recalls),line("files",s.files),
  line("notes folder",s.root_reachable?"online":"offline")])])])}

tabs();render();
</script></body></html>
"""
